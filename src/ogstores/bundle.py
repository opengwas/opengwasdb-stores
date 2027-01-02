"""Load and validate Release Bundles without inspecting Store artifacts.

``check()`` owns registry-side structure only: bundle identity and provenance,
declared bundle files, checksum syntax, Release Status, lineage, the shared
``analyses.tsv`` contract, and a mapped bundle's Column Map. It accumulates
errors and never raises, so CI and a Manifest Generator can report every defect
from one pass. It does not resolve source files, construct artifact paths, or
open a Store.

See docs/spec/store-release-workflow.md and ADRs 0017, 0022, 0023, and 0028.
"""

from __future__ import annotations

import csv
import functools
import hashlib
import io
import json
import math
import os
import re
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import yaml

from ogstores import besd_sources, record_files
from ogstores.manifest import EXCLUDE_COLUMN, classify_exclusion
from ogstores.paths import is_valid_store_id

# `opengwasdb.model` is imported inside the functions that read analyses.tsv,
# not here. Every process that imports `ogstores` imports this module: the
# release entry point, each Snakemake parse of the release workflow, the
# parent-death supervisor. Importing opengwasdb's model costs each of them
# about 1.5s, and the release path never reads an analyses table.
if TYPE_CHECKING:
    from opengwasdb.model import analyses as opengwasdb_analyses

REPO_ROOT: Path = Path(__file__).resolve().parents[2]

VALID_STATUSES: frozenset[str] = frozenset({
    "candidate",
    "accepted",
    "built",
    "validated",
    "superseded",
    "withdrawn",
})

# What each Release Status means, in lifecycle order, for a reader who sees one on a Store
# (og-dev-hub's Stores page reads it). docs/spec/store-release-workflow.md, "Status
# lifecycle and transitions" and "The Release Status a Validation Record gives", is the
# rule, with analysis_catalog.policy's for which releases are served; these are their
# words for a reader. A GWAS Store has no "served" or "published" status: whether the
# Data API serves it follows from these, and "published" is an Increment Bundle's. tests/bundle/test_status_meanings.py keeps the
# keys equal to VALID_STATUSES.
RELEASE_STATUS_MEANINGS: dict[str, str] = {
    "candidate": "Proposed by Manifest Generation and still under evaluation; not yet accepted as the input to a build.",
    "accepted": "Accepted by a person as the frozen input to a build; not built yet.",
    "built": "Built by opengwasdb, but not served yet: the Analysis Catalog lists only validated releases. Moving it to validated is a reviewed step, so a built release may already have passed validation.",
    "validated": "Built, passed opengwasdb validate (any warnings stay in its Validation Record), and moved to validated in review. The Analysis Catalog lists it, so the Data API serves it, unless it is a Trial release or embargoed.",
    "superseded": "Replaced by a newer Store Release, which it names; the Analysis Catalog resolves its old identifiers to that successor.",
    "withdrawn": "Retracted, for good: a withdrawn release is never built again.",
}

LEGAL_STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    "candidate": frozenset({"candidate", "accepted", "withdrawn", "superseded"}),
    "accepted": frozenset({"accepted", "built", "withdrawn", "superseded"}),
    "built": frozenset({"built", "validated", "superseded", "withdrawn"}),
    "validated": frozenset({"validated", "superseded", "withdrawn"}),
    "superseded": frozenset({"superseded", "withdrawn"}),
    "withdrawn": frozenset({"withdrawn"}),
}

# The Release Statuses the release workflow may build (#247). `accepted` is the
# human-frozen input the build rests on; `built` and `validated` keep a re-run,
# or a `--config force=1` replacement, working. A `candidate` has not been
# accepted, and `superseded` and `withdrawn` are retired. This set is the one
# statement of the rule: callers ask the functions below.
BUILDABLE_STATUSES: frozenset[str] = frozenset({"accepted", "built", "validated"})

# Release-level identity and provenance required by the current bundle contract.
# The identity file trims to identity, lineage, status, creation time, source
# snapshot identity, prose, and the generation command log (issue #136).
# Cadence, Source Collection, source defaults, the sidecar pointer map, and the
# standalone build_environment block were removed because they are derived
# elsewhere or read by no code. `association_coverage` was removed by ADR 0029
# for the same reason and is restored by ADR 0040 (#341): the Analysis Catalog
# reads it, and opengwasdb#298 makes it a build input.
RELEASE_REQUIRED_KEYS: tuple[str, ...] = (
    "store_id",
    "label",
    "association_coverage",
    "status",
    "source_snapshot_id",
    "created_at",
    "description",
    "generator",
)

BUILD_REQUIRED_KEYS: tuple[str, ...] = (
    "store_id",
    "layout",
    "completion_state",
    "post",
)

# The Build Recipe blocks that produce a Store, `build` for an observed-only
# release and `complete` for a Reference-Completed one. Each is also the name of
# the execution Step it plans (`ogstores.run`).
STORE_PRODUCING_STEPS: frozenset[str] = frozenset({"build", "complete"})
CPRA_REFERENCE_FLAGS: tuple[str, ...] = ("byte-genome", "dbsnp")

# Optional named Indexed Variant Subset declarations (stores #209, epic #214).
# A Build Recipe may declare one or more; `plan()` turns each into a
# `build-indexed-subset` Step. The declaration names a maintained variant-list
# Reference Resource by `resource_id` and records the resolved `variant_list`
# path and `reference_assembly` it uses, so the immutable bundle is
# self-contained and `plan()` needs no resource I/O. Ragged Store Releases have
# no Dense Component to index, so they reject any declaration rather than
# silently dropping it (CONTRIBUTING's fail-loud rule; epic #214 non-goal).
INDEXED_SUBSETS_KEY: str = "indexed_subsets"
INDEXED_SUBSET_STEP_PREFIX: str = "indexed-subset-"
# The subset-name grammar is opengwasdb's own (`_NAME_RE`,
# `opengwas/layouts/dense/indexed_subsets.py`), so a name the planner accepts is
# one the consumer accepts. The registry is additionally stricter in rejecting
# `..`, because the name becomes part of a record filename.
INDEXED_SUBSET_NAME_RE: re.Pattern[str] = re.compile(
    r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z"
)
INDEXED_SUBSET_REQUIRED_KEYS: tuple[str, ...] = (
    "name",
    "resource_id",
    "variant_list",
    "reference_assembly",
)
INDEXED_SUBSET_OPTIONAL_KEYS: tuple[str, ...] = ("checksum", "options")
# Dense and Hybrid releases have a self-contained Dense Component; Ragged does
# not (ADR 0061 in the sibling `opengwasdb` repository).
INDEXED_SUBSET_LAYOUTS: frozenset[str] = frozenset({"dense", "hybrid"})
# An `options` key that re-specifies an input the runtime verifies would let the
# executed CLI consume a different list or assembly than the one hashed and
# checked -- a silent integrity failure. Keys are normalised exactly as
# `render_options` renders them (`str(key).strip().lstrip("-")`).
INDEXED_SUBSET_RESERVED_OPTION_KEYS: frozenset[str] = frozenset(
    {"variant-list", "reference-assembly"}
)


def normalize_option_key(key: object) -> str:
    """The flag name `render_options` derives from an `options` key (ADR 0023)."""
    return str(key).strip().lstrip("-")


def reserved_options(options: Mapping[Any, Any], reserved: Iterable[str]) -> list[str]:
    """The `options` keys, as written, that render as one of the `reserved` flags.

    A reserved flag is one the registry composes from a verified input of its
    own; passed through `options`, it would reach the CLI unverified. The
    comparison is against the flag the key *sets*, not the whole key: a key may
    carry its value after an `=`, and `{"min-cor=0.5": true}` renders the one
    token `--min-cor=0.5`, which the CLI's parser reads exactly as
    `--min-cor 0.5` (issue #341).
    """
    flags = frozenset(reserved)
    return sorted(
        str(key) for key in options if normalize_option_key(key).split("=", 1)[0] in flags
    )


def unrenderable_options(options: Mapping[Any, Any]) -> list[str]:
    """The `options` keys, as written, whose value cannot render as CLI tokens.

    `plan.render_options` (ADR 0023) turns a bool into a bare flag, a list into
    one flag occurrence per item and anything else into `str(value)`. A mapping
    would arrive as its own repr, and `null` or an empty list as nothing at all
    -- an option the declaration states and the command never sees. Both are the
    silently-dropped-instruction class the registry refuses, so a value must be
    a string, number or bool, or a non-empty list of those.
    """

    def renders(value: object) -> bool:
        scalars = (str, int, float, bool)
        if isinstance(value, scalars):
            return True
        return (
            isinstance(value, (list, tuple))
            and bool(value)
            and all(isinstance(item, scalars) for item in value)
        )

    return sorted(str(key) for key, value in options.items() if not renders(value))


def is_valid_indexed_subset_name(name: object) -> bool:
    """Return True if `name` is a filesystem- and consumer-safe subset name."""
    return (
        isinstance(name, str)
        and ".." not in name
        and INDEXED_SUBSET_NAME_RE.fullmatch(name) is not None
    )


def indexed_subset_step_name(name: str) -> str:
    """The execution Step name carrying one declared subset's identity."""
    return f"{INDEXED_SUBSET_STEP_PREFIX}{name}"


# Legacy Trial Store Releases where required Analysis metadata is unpopulated
# in upstream BESD sources and cannot be resolved without external study metadata
# (issue #134). Blank required values are tolerated strictly for these two named
# releases; any new release (including any future ragged-BESD or completed release)
# must provide valid required values or fail check().
LEGACY_BLANK_ANALYSIS_RELEASES: frozenset[str] = frozenset({"OGS-00001", "OGS-00002"})

# Legacy Trial Store Releases whose ``analysis_id`` predates the rule below
# (issue #319). OGS-00001 and OGS-00002 carry eQTLGen's ``<probe>::<tissue>``
# ids, and an accepted bundle is not edited (ADR 0004), so they keep them and
# disclose the gap instead. Strictly scoped to those two: a rebuilt or any new
# ragged-BESD release -- the 19,250-Analysis eQTLGen build among them -- names
# its Analyses by bare probe id and must satisfy the rule.
LEGACY_ANALYSIS_ID_RELEASES: frozenset[str] = frozenset({"OGS-00001", "OGS-00002"})

# The Analysis Catalog names an Analysis ``<store_id>:<analysis_id>`` (ADR
# 0039), and a client splits that on ``:`` to get its two parts.
# ``analysis_id`` is also the filename of the resolver's per-Analysis record,
# and ``:`` is not legal in a Windows filename. The registry owns this guard
# because the pinned
# ``opengwasdb.model.analyses.validate_analyses()`` accepts any string in the
# column (ADR 0017); retire it in favour of the upstream validator if
# OpenGWASDB ever adopts the rule (issue #319).
_ANALYSIS_ID_RE: re.Pattern[str] = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")

# The Association Coverage values a Store Release declares (#341): what
# associations its Store is expected to hold. One vocabulary for the registry
# and for opengwasdb (opengwas/opengwasdb#298), which renamed its own ``full``
# to ``gwas``; this replaced ``full_gwas`` and ``cis_plus_signals``. A region
# policy filters to ``cis_and_signals`` or ``signals_only`` only
# (``manifest_generation.region_filter.REGION_POLICY_COVERAGES``).
ASSOCIATION_COVERAGES: tuple[str, ...] = (
    "gwas",
    "cis",
    "cis_and_signals",
    "signals_only",
)

# The layouts whose Store holds a cell for every (variant, Analysis), so the
# only Association Coverage they can carry is `gwas`
# (opengwas/opengwasdb#298, `COVERAGES_BY_LAYOUT`): an association outside that
# coverage would be indistinguishable from one the source did not report.
DENSE_COMPONENT_ONLY_GWAS_COVERAGE: frozenset[str] = frozenset({"dense", "hybrid"})

# The controlled vocabulary for ``assigned_ancestry``: the seven super-population
# codes the ancestry-mixture Reference Resource assigns (see
# resources/reference-resources/ukb-ancestry-mixture-hg38/resource.yaml and
# docs/release-metadata-schema.md). Free-text Source Ancestry Labels such as
# "European" are provenance, not Assigned Ancestry, and are rejected here so the
# two vocabularies cannot silently read as the same fact (issue #133).
SUPERPOPULATIONS: tuple[str, ...] = (
    "AFR",
    "AMR",
    "EAS",
    "EUR",
    "MID",
    "NAF",
    "SAS",
)

# Who may read a Store or an LD resource: the ``access_posture`` a release config
# and an LD Store Registry record each declare. Here, not in ``manifest_generation``,
# because ``ld_registry`` reads it too and must import from an installed copy, which
# ``manifest_generation`` refuses (og-dev-hub reads the LD Store Registry that way).
ACCESS_POSTURES: tuple[str, ...] = ("public", "controlled", "embargoed")

# ``trait_ontology_id`` is a controlled-vocabulary term for a Trait, never a
# gene or protein identifier. Issue #130 wrote an authority-qualified Ensembl
# gene id (``ENSEMBL:ENSG...``) into it and named the authority in
# ``trait_ontology_label``, silently asserting that a gene *is* the trait
# (issue #141). ``RETIRED_ANALYSIS_COLUMNS`` cannot catch this: the column is
# legitimate and only its vocabulary was wrong. This rejects the identifier
# authorities a gene or protein target would carry -- Ensembl (bare or
# authority-qualified), HGNC, Entrez/NCBI Gene, and UniProt -- so the class
# cannot recur. A gene symbol in ``analysis_label`` and coordinates in
# ``trait_chr``/``trait_bp``/the target sidecar remain the gene's real home.
_GENE_SHAPED_TRAIT_ONTOLOGY_ID: re.Pattern[str] = re.compile(
    r"\A(?:ENSEMBL:|ENS[A-Z]*[GT]\d+(?:\.\d+)?|HGNC:|ENTREZ:|ENTREZGENE:|"
    r"NCBIGENE:|UNIPROT:)",
    re.IGNORECASE,
)

# Authority names that describe the identifier's vocabulary rather than the
# Trait it identifies. #130 stored ``Ensembl`` here; a trait label belongs in
# the field instead (issue #141).
_TRAIT_ONTOLOGY_AUTHORITY_LABELS: frozenset[str] = frozenset(
    {"ensembl", "hgnc", "entrez", "entrezgene", "entrez gene", "ncbigene", "uniprot"}
)

# A ``trait_ontology_id`` holds one CURIE, or several joined by exactly ", " in
# the source's order when the source maps the Trait to more than one term
# (GWAS Catalog's ``MAPPED_TRAIT_URI``, #286). Each term is a CURIE --
# ``EFO:0004839``, ``OBA:VT0001253``, ``Orphanet:101960`` -- never a URI.
TRAIT_ONTOLOGY_ID_SEPARATOR: str = ", "
_TRAIT_ONTOLOGY_CURIE: re.Pattern[str] = re.compile(
    r"[A-Za-z][A-Za-z0-9._-]*:[A-Za-z0-9][A-Za-z0-9._-]*"
)

def trait_ontology_id_terms(value: str) -> list[str]:
    """The terms of a ``trait_ontology_id`` value, in order; empty for a blank value.

    The one split rule (#286): split on every comma and strip each part, so a
    malformed list (``A,B``, padding, an empty term) still yields its terms for
    the guards. Whether the value is in canonical form is a separate question:
    :func:`is_canonical_trait_ontology_id`.
    """
    return [part.strip() for part in value.split(",")] if value else []


def is_trait_ontology_curie(term: str) -> bool:
    """Whether one ``trait_ontology_id`` term is a CURIE."""
    return _TRAIT_ONTOLOGY_CURIE.fullmatch(term) is not None


def is_canonical_trait_ontology_id(value: str) -> bool:
    """Whether ``value`` is blank, one CURIE, or CURIEs joined by exactly ``", "``."""
    terms = trait_ontology_id_terms(value)
    return all(map(is_trait_ontology_curie, terms)) and (
        TRAIT_ONTOLOGY_ID_SEPARATOR.join(terms) == value
    )


def is_gene_shaped_trait_ontology_id(value: str) -> bool:
    """Whether any term of ``value`` is a gene or protein identifier (#141).

    Every term is checked, so a gene identifier cannot hide behind an ontology
    term in a list (#286).
    """
    return any(_GENE_SHAPED_TRAIT_ONTOLOGY_ID.match(term) for term in trait_ontology_id_terms(value))


def is_authority_name_trait_ontology_label(label: str) -> bool:
    """Whether ``label`` names an identifier authority rather than a Trait (#141).

    The label is checked whole, as #141 defines it, and never split: a term's
    own label may contain a comma (``osteoarthritis, hip``).
    """
    return label.strip().lower() in _TRAIT_ONTOLOGY_AUTHORITY_LABELS

# Store-level descriptive metadata that is derived from the membership table.
# Names intentionally match their source columns: in particular, ``context``
# is not renamed to ``assay`` because the Analysis contract has no assay field.
#: ``sidecars/quality_checks.tsv`` (#285, ADR 0036): every Analysis's Quality
#: Check results. Optional: a bundle emitted before #285 has none. Present, it
#: is validated by :func:`_check_quality_checks`. Store Release Build never
#: reads it; membership is already decided in ``analyses.tsv``.
QUALITY_CHECKS_SIDECAR: str = "sidecars/quality_checks.tsv"
#: Its leading columns; each check then adds ``<check>`` and ``<check>_measured``.
QUALITY_CHECK_LEADING_COLUMNS: tuple[str, ...] = (
    "analysis_id",
    "exclude_from_build",
    "exclusion_reason",
)
QUALITY_CHECK_MEASURED_SUFFIX: str = "_measured"
#: The controlled ``<check>`` result vocabulary.
QUALITY_CHECK_RESULTS: tuple[str, ...] = (
    "passed",
    "failed",
    "not_applicable",
    "unmeasured",
    "invalid",
    # The measurement fails the test, but a declared release policy keeps the
    # Analysis and records the finding (#287: Assigned Ancestry trusted from the
    # source for an Analysis with no allele frequencies).
    "warning",
)
#: The exclusions sidecar, whose ``reason`` the Quality Check sidecar must agree with.
EXCLUSIONS_SIDECAR: str = "sidecars/exclusions.tsv"
#: ``sidecars/sparse_regions.tsv``: a region-filtered bundle's recorded regions
#: (issue #459, opengwas/opengwasdb#430). One row per region -- an Analysis's cis
#: region where it has a Trait position, and each of its significant trans
#: regions within its own boundary -- with the genome build it is stated in. Its
#: leading columns are the ones the engine reads by name out of the header, so
#: the bundle's own file is the table the caller passes. ``build-ragged-ssf`` is
#: given it as ``--regions`` and keeps it in the Store as ``regions.tsv``, which
#: completion then reads with no flag of its own. Absent: the build is planned
#: with no regions, exactly as before #459.
SPARSE_REGIONS_SIDECAR: str = "sidecars/sparse_regions.tsv"
#: ``sidecars/not_imputed.json``: the Analyses a Hybrid completion of this release
#: leaves Observed-Only, each with its reason (#618, opengwasdb #579). It is the
#: engine's ``--not-imputed`` contract, a JSON object of ``analysis_id`` to reason,
#: as Manifest Generation renders it from the release config's
#: ``release_policy.not_imputed`` (:func:`render_not_imputed`). The Build Recipe
#: binds its sha256 (``not_imputed``, :func:`not_imputed_binding`), so a table
#: dropped, added or edited after generation is refused rather than changing which
#: Analyses a completion fills. A completion phase is given its staged copy
#: (``paths.not_imputed_path``) as ``--not-imputed``; the build phase never reads it.
NOT_IMPUTED_SIDECAR: str = "sidecars/not_imputed.json"
#: ``sidecars/source_repairs.tsv`` (ADR 0046 §9, #643): the repaired copies the bundle's rows read,
#: one row per Analysis, each copy's checksum its row's ``checksum``. Manifest Generation writes it
#: when any row reads one; an Increment's replacement from a repaired copy carries its row, and the
#: fold creates the file in a bundle that has none. A forced rebuild of a release corrected by
#: ``linear_0_1`` goes ahead only from the copy it names (``ogstores.amendment``).
SOURCE_REPAIRS_SIDECAR: str = "sidecars/source_repairs.tsv"
SOURCE_REPAIRS_COLUMNS: tuple[str, ...] = (
    "analysis_id", "repair", "fault", "original_sha256", "sha256", "parameters",
)
#: ``sidecars/source_lifts.tsv`` (ADR 0046 §3, #643): the GRCh38 files lifted from a GRCh37 original
#: that the bundle's rows read, one row per Analysis, each lifted file's checksum its row's
#: ``checksum``: the original's, the chain's and both reference sequences' checksums, the converter,
#: the rows read and lost, by reason (canonical JSON), and the conversion receipt's checksum. Carried
#: like ``source_repairs.tsv``: the fold creates it in a bundle that has none.
SOURCE_LIFTS_SIDECAR: str = "sidecars/source_lifts.tsv"
SOURCE_LIFTS_COLUMNS: tuple[str, ...] = (
    "analysis_id", "original_sha256", "sha256", "chain_sha256", "source_reference_sha256",
    "target_reference_sha256", "converter", "rows_read", "rows_lost", "lost_by_reason", "receipt_sha256",
)
#: The keys of an Acquisition Manifest ``lift`` cell: the lift's facts, not the files' paths.
LIFT_KEYS: tuple[str, ...] = (
    "chain_sha256", "source_reference_sha256", "target_reference_sha256", "converter", "rows_read",
    "rows_lost", "lost_by_reason", "receipt_sha256",
)
#: And, only for a file whose conversion also gave it an LD panel's frequencies, which panel.
#: ``analyses.tsv`` says so as ``eaf_source``, so the sidecar does not repeat it.
LIFT_PANEL_KEY = "panel_frequency"
_LIFT_SHA256_KEYS = ("chain_sha256", "source_reference_sha256", "target_reference_sha256", "receipt_sha256")


def lift_errors(lift: Any) -> list[str]:
    """Why a lift record (:data:`LIFT_KEYS`) is not one: its keys, checksums and counts, which must add up."""
    if not isinstance(lift, Mapping) or set(lift) - {LIFT_PANEL_KEY} != set(LIFT_KEYS):
        return [f"a lift records exactly {', '.join(LIFT_KEYS)}, and {LIFT_PANEL_KEY} if it filled frequencies"]
    errors = [f"{key} {lift[key]!r} is not a lower-case sha256" for key in _LIFT_SHA256_KEYS
              if not (isinstance(lift[key], str) and re.fullmatch(r"[0-9a-f]{64}", lift[key]))]
    if not (isinstance(lift["converter"], str) and lift["converter"].strip()):
        errors.append("converter is blank")
    if LIFT_PANEL_KEY in lift:
        panel = lift[LIFT_PANEL_KEY]
        if not (isinstance(panel, Mapping) and set(panel) == {"panel_id", "panel_sha256"}
                and isinstance(panel["panel_id"], str) and panel["panel_id"].strip()
                and isinstance(panel["panel_sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", panel["panel_sha256"])):
            errors.append(f"{LIFT_PANEL_KEY} {panel!r} is not a panel_id and a panel_sha256")
    counts = (lift["rows_read"], lift["rows_lost"])
    lost = lift["lost_by_reason"]
    if not all(type(c) is int and c >= 0 for c in counts) or lift["rows_lost"] > lift["rows_read"]:
        errors.append(f"rows_read {lift['rows_read']!r} and rows_lost {lift['rows_lost']!r} are not counts")
    elif not (isinstance(lost, Mapping) and all(type(v) is int and v >= 0 for v in lost.values())):
        errors.append("lost_by_reason is not a count per reason")
    elif sum(lost.values()) != lift["rows_lost"]:
        errors.append(f"lost_by_reason adds to {sum(lost.values())}, not rows_lost {lift['rows_lost']}")
    return errors


def source_lifts_errors(
    where: str, header: Sequence[str], body: Sequence[Sequence[str]], checksums: Mapping[str, str], scope: str
) -> list[str]:
    """Why a ``source_lifts.tsv`` table does not describe the rows whose checksums are `checksums`."""
    if tuple(header) != SOURCE_LIFTS_COLUMNS:
        return [f"{where} has columns {list(header)}, not {list(SOURCE_LIFTS_COLUMNS)}"]
    errors: list[str] = []
    seen: set[str] = set()
    for cells in body:
        record = dict(zip(header, cells))
        analysis_id = record["analysis_id"]
        if analysis_id in seen:
            errors.append(f"{where}: {analysis_id!r} is named twice")
        seen.add(analysis_id)
        if analysis_id not in checksums:
            errors.append(f"{where}: {analysis_id!r} is not {scope}")
        elif record["sha256"] != checksums[analysis_id]:
            errors.append(f"{where}: {analysis_id!r} names the lifted file {record['sha256']!r}, not its row's "
                          f"checksum {checksums[analysis_id]!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", record["original_sha256"]):
            errors.append(f"{where}: {analysis_id!r} names no original checksum")
        try:
            lift = {key: record[key] for key in LIFT_KEYS} | {
                "rows_read": int(record["rows_read"]), "rows_lost": int(record["rows_lost"]),
                "lost_by_reason": json.loads(record["lost_by_reason"]),
            }
        except ValueError:
            errors.append(f"{where}: {analysis_id!r} records counts that are not numbers or JSON")
            continue
        errors += [f"{where}: {analysis_id!r}: {problem}" for problem in lift_errors(lift)]
    return errors


def lift_row(analysis_id: str, original_sha256: str, sha256: str, lift: Mapping[str, Any]) -> str:
    """One ``source_lifts.tsv`` line for a lifted file."""
    cells = {"analysis_id": analysis_id, "original_sha256": original_sha256, "sha256": sha256,
             **{key: lift[key] for key in LIFT_KEYS}}
    cells["lost_by_reason"] = json.dumps(dict(lift["lost_by_reason"]), sort_keys=True, separators=(",", ":"))
    return "\t".join(str(cells[column]) for column in SOURCE_LIFTS_COLUMNS)


#: What a repaired copy was made with (#643), by name: the case fraction a ``linear_0_1`` or
#: ``neff_z_to_log_or`` copy used, and the effective N the latter checked its SEs against. One
#: canonical JSON object, the Acquisition Manifest's ``repair_parameters`` and this sidecar's
#: ``parameters``, bound to the copy by its checksum, and compared with the reviewed counts
#: before resolution and before a forced rebuild: a copy made with other counts carries
#: effects on another scale than the counts it is emitted with.
REPAIR_PARAMETERS: tuple[str, ...] = ("case_fraction", "neff_expected")
#: The repairs whose copy depends on counts, and the parameters each must record. The two
#: ``per_genotype_sd_*`` repairs (ADR 0046 §9, the owner's decision of 27 December 2026) scale a
#: per-SD-of-genotype effect by sqrt(k(1-k)) or its inverse besides 1/sqrt(2p(1-p)).
COUNTED_REPAIRS: Mapping[str, tuple[str, ...]] = {
    "linear_0_1": ("case_fraction",),
    "neff_z_to_log_or": ("case_fraction", "neff_expected"),
    "per_genotype_sd_standardised": ("case_fraction",),
    "per_genotype_sd_lmor": ("case_fraction",),
}
#: The tool records the fraction it computed from the same counts, so only rounding may differ.
REPAIR_PARAMETER_TOLERANCE: float = 1e-9


def repair_parameters_text(parameters: Mapping[str, float]) -> str:
    """Repair parameters as a table cell holds them: one canonical JSON object."""
    return json.dumps(dict(parameters), sort_keys=True, separators=(",", ":"))


def parse_repair_parameters(text: str) -> dict[str, float]:
    """A repair-parameters cell's object, or raise ``ValueError`` saying why it is not one."""
    try:
        parameters = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"repair parameters {text!r} are not JSON: {exc}") from None
    if not isinstance(parameters, dict) or not parameters:
        raise ValueError(f"repair parameters {text!r} are not a non-empty JSON object")
    unknown = sorted(set(parameters) - set(REPAIR_PARAMETERS))
    if unknown:
        raise ValueError(f"repair parameters name {unknown}, not among {list(REPAIR_PARAMETERS)}")
    for name, number in parameters.items():
        if type(number) not in (int, float) or not math.isfinite(number) or number <= 0:
            raise ValueError(f"repair parameter {name} {number!r} is not a positive finite number")
    if parameters.get("case_fraction", 0.5) >= 1:
        raise ValueError(f"repair parameter case_fraction {parameters['case_fraction']!r} is not below 1")
    return {name: float(number) for name, number in parameters.items()}


def expected_repair_parameters(repair: str, n_cases: str, n_controls: str) -> dict[str, float] | None:
    """What a ``repair`` copy made from these counts records, or ``None`` for unusable counts."""
    try:
        cases, controls = float(n_cases), float(n_controls)
    except ValueError:
        return None
    if not (cases > 0 and controls > 0 and math.isfinite(cases + controls)):
        return None
    expected = {"case_fraction": cases / (cases + controls),
                "neff_expected": 4 * cases * controls / (cases + controls)}
    return {name: expected[name] for name in COUNTED_REPAIRS[repair]}


def repair_parameters_differences(
    repair: str, recorded: Mapping[str, float], n_cases: str, n_controls: str
) -> list[str] | None:
    """Each recorded parameter these counts would not give, by name; ``None`` for unusable counts."""
    expected = expected_repair_parameters(repair, n_cases, n_controls)
    if expected is None:
        return None
    return [
        f"{name} {recorded.get(name, math.nan):.6g}, not {value:.6g}"
        for name, value in expected.items()
        if not math.isclose(recorded.get(name, math.nan), value, rel_tol=REPAIR_PARAMETER_TOLERANCE)
    ]
#: The Build Recipe key binding it: ``not_imputed: {sha256: <64 lower-case hex>}``.
NOT_IMPUTED_KEY: str = "not_imputed"
#: How many row-level errors one sidecar reports before summarising the rest.
_MAX_SIDECAR_ROW_ERRORS: int = 10

#: The Source Reader Capability that reads a tabular collection through a Column
#: Map (#292, ADR 0036; opengwasdb ADR 0063). A bundle with an Analysis read
#: through it binds its map in the Build Recipe and carries it; see
#: :func:`_check_column_map`.
COLUMN_MAP_CAPABILITY: str = "opengwasdb.column-map"
#: The Build Recipe key binding the map; see :class:`ColumnMapBinding`.
COLUMN_MAP_KEY: str = "column_map"
COLUMN_MAP_BINDING_KEYS: tuple[str, ...] = ("name", "sha256", "file")
#: Where a bundle carries the map it binds: ``column_maps/<file>``.
COLUMN_MAPS_DIR: str = "column_maps"
COLUMN_MAP_SUFFIX: str = ".toml"
#: Lower-case, as ``hashlib`` writes it, so the binding compares byte for byte
#: with the Resolution Record's fingerprint.
_SHA256_RE: re.Pattern[str] = re.compile(r"\A[0-9a-f]{64}\Z")
#: The flag Store Release Build will compose from the binding; ``options`` may not pass it.
_COLUMN_MAP_OPTIONS: frozenset[str] = frozenset({"column-map"})

#: The keys a Build Recipe's ``variant_reference`` pre-stage block goes by (``ogstores.plan``).
_VARIANT_REFERENCE_BLOCKS: tuple[str, ...] = ("variant_reference", "variant-reference")
_READER_OPTION: str = "source-reader-capability"

SUMMARY_COLUMNS: tuple[str, ...] = (
    "first_author",
    "publication_pmid",
    "tissue",
    "context",
    "assigned_ancestry",
    "sample_size",
    "source_url",
)

_IDENTIFIER_SUMMARY_COLUMNS: tuple[str, ...] = (
    "first_author",
    "publication_pmid",
    "tissue",
    "context",
    "assigned_ancestry",
)

_HEX_PATTERNS: dict[int, re.Pattern[str]] = {
    length: re.compile(rf"\A[0-9a-fA-F]{{{length}}}\Z")
    for length in (32, 40, 64)
}


def _is_valid_hex(value: object, length: int) -> bool:
    pattern = _HEX_PATTERNS.get(length) or re.compile(
        rf"\A[0-9a-fA-F]{{{length}}}\Z"
    )
    return isinstance(value, str) and pattern.fullmatch(value.strip()) is not None


def is_legal_status_transition(from_status: str, to_status: str) -> bool:
    """Return whether a Release Status transition is in the lifecycle graph."""
    return to_status in LEGAL_STATUS_TRANSITIONS.get(from_status, ())


def validate_status_transition(from_status: str, to_status: str) -> list[str]:
    """Return all vocabulary/transition errors for one status change."""
    errors: list[str] = []
    if from_status not in VALID_STATUSES:
        errors.append(
            f"invalid current status {from_status!r}; expected one of "
            f"{sorted(VALID_STATUSES)}"
        )
    if to_status not in VALID_STATUSES:
        errors.append(
            f"invalid target status {to_status!r}; expected one of "
            f"{sorted(VALID_STATUSES)}"
        )
    if not errors and not is_legal_status_transition(from_status, to_status):
        errors.append(
            f"illegal status transition from {from_status!r} to {to_status!r}; "
            f"allowed transitions from {from_status!r}: "
            f"{sorted(LEGAL_STATUS_TRANSITIONS[from_status])}"
        )
    return errors


@dataclass(frozen=True)
class Bundle:
    store_id: str
    root: Path
    release: dict[str, Any]
    build: dict[str, Any]
    analyses_path: Path
    validation: dict[str, Any] | None = None
    #: The bundle's recorded regions table, ``sidecars/sparse_regions.tsv``, or
    #: ``None`` when it carries none (issue #459). Read once by :func:`load`, so
    #: `plan()` decides ``--regions`` without touching the filesystem, and the
    #: run-time capability guard reads the same answer.
    sparse_regions_path: Path | None = None
    #: Why the entry at ``sparse_regions_path`` is not a carried table, or ``None``
    #: (issue #459). A bundle with a symbolic link or a directory there has not
    #: recorded nothing: it has recorded something this registry does not carry,
    #: so ``check()`` reports it and `plan()` refuses it rather than planning the
    #: build without the regions the bundle meant to record.
    sparse_regions_defect: str | None = None
    #: The bundle's carried ``sidecars/not_imputed.json``, or ``None`` when it
    #: carries none (#618); read once by :func:`load`, as the regions table is.
    not_imputed_path: Path | None = None
    #: Why the entry at ``not_imputed_path`` is not a carried file, or ``None`` (#618).
    not_imputed_defect: str | None = None

    @property
    def status(self) -> str | None:
        # A release.yaml that is not a mapping has no status; check() reports it.
        return self.release.get("status") if isinstance(self.release, Mapping) else None

    @property
    def label(self) -> str | None:
        return self.release.get("label")

    @property
    def layout(self) -> str | None:
        return self.build.get("layout")

    @property
    def completion_state(self) -> str | None:
        return self.build.get("completion_state")

    @property
    def derived_from(self) -> str | None:
        return self.release.get("derived_from")

    @property
    def trial(self) -> bool:
        """Whether this is a Trial Store Release; absent means it is not (#321).

        A reader that does not gate on `check()` -- the master list, the
        Analysis Catalog's serving policy -- must not read `trial: "yes"`, `1`
        or `null` as "not a trial": that would serve a Trial Store Release. So
        only an absent key answers `False`, and any other value than a YAML
        boolean raises rather than being coerced (CONTRIBUTING: fail loudly
        rather than silently substituting data).
        """
        release = self.release if isinstance(self.release, Mapping) else {}
        if "trial" not in release:
            return False
        value = release["trial"]
        if isinstance(value, bool):
            return value
        raise ValueError(
            f"{self.store_id}: release.yaml trial must be a YAML boolean, "
            f"got {value!r}"
        )

    @property
    def association_coverage(self) -> str:
        """What associations this Store Release holds: one of the four values (#341).

        The Analysis Catalog shows it and counts Analyses by it, and refuses a
        bundle `check()` rejects before reading any fact. A reader that has not
        gated must still not read an absent, unknown or non-string value as a
        default -- that would show a layout's coverage as the Store's -- so
        anything outside the vocabulary raises rather than answering one
        (ADR 0040).
        """
        release = self.release if isinstance(self.release, Mapping) else {}
        value = release.get("association_coverage")
        if not isinstance(value, str) or value not in ASSOCIATION_COVERAGES:
            raise ValueError(
                f"{self.store_id}: release.yaml association_coverage must be one of "
                f"{', '.join(ASSOCIATION_COVERAGES)}, got {value!r}"
            )
        return value

    @property
    def superseded_by(self) -> str | None:
        """The `store_id` of the Store Release that replaced this one (#321)."""
        return self.release.get("superseded_by")

    @property
    def completes_own_store(self) -> bool:
        """Whether this release completes its own published Store under its id (ADR 0037).

        A `reference_completed` release with no `derived_from` is published
        twice: its build phase publishes the Observed-Only Store, and its
        completion phase replaces it. With `derived_from` it is a two-id child
        of that parent (ADR 0007), as before.
        """
        return self.completion_state == "reference_completed" and not self.derived_from

    @property
    def validation_path(self) -> Path | None:
        path = self.root / "validation.yaml"
        return path if path.is_file() else None


class NotBuildableError(ValueError):
    """The release workflow was asked to build a bundle its Release Status does not allow (#247)."""


def observed_flag(observed: Mapping[str, Any], key: str) -> bool | None:
    """A Validation Record's `observed` flag (`has_hm3`, `has_rho`; #502): true, false, or None when null or absent.

    The one rule for every reader of the flags; any other value is refused
    with ValueError rather than read as true or false.
    """
    value = observed.get(key)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"observed.{key} {value!r} is not true, false or null")
    return value


def top_hit_counts_text(observed: Mapping[str, Any]) -> str | None:
    """`observed.n_top_hits` as compact JSON, keyed by threshold and sorted, or None while null (#502).

    The one encoding the master list and the Analysis Catalog publish. A value
    that is not a mapping is refused with ValueError.
    """
    value = observed.get("n_top_hits")
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f"observed.n_top_hits {value!r} is not a mapping from threshold to count")
    return json.dumps({str(k): v for k, v in value.items()}, sort_keys=True, separators=(",", ":"))


def is_completion_pending(bundle: Bundle, published: str | None) -> bool:
    """Whether `published` is the Observed-Only Store this release's completion has not replaced yet.

    One predicate for every reader of the published completion state: the
    master list marks such a row "completion pending" and readiness reports it
    as the declared order of business (issue #307). Only a release that
    completes its own Store publishes an Observed-Only Store under the id it
    will complete; a two-id child publishes only its completed Store, so for it
    the same pair is a contradiction and not a pending completion (ADR 0007,
    ADR 0037).
    """
    return bundle.completes_own_store and published == "observed_only"


#: The completion states a Store can be published in, the only values the
#: register-written `observed.completion_state` may take (#307, ADR 0037).
PUBLISHED_COMPLETION_STATES: tuple[str, ...] = ("observed_only", "reference_completed")


def published_completion_state(bundle: Bundle) -> str:
    """The completion state of the Store users can query, never the bundle's declaration (#307).

    `register` records it as `observed.completion_state` in the Validation Record of
    each publication, so a release that completes its own Store reads `observed_only`
    while completion runs and `reference_completed` after the swap (ADR 0037). The
    master list and the Analysis Catalog both read it here (stores#611). A record
    that contradicts its bundle, or names an undocumented state, raises ValueError.
    """
    store_id = bundle.store_id
    declared = bundle.completion_state or ""
    validation = bundle.validation or {}
    observed = validation.get("observed", {})
    if "completion_state" in observed:
        recorded = observed["completion_state"]
        if recorded not in PUBLISHED_COMPLETION_STATES:
            raise ValueError(
                f"{store_id}: validation.yaml records observed.completion_state "
                f"{recorded!r}, not one of the documented states "
                f"{sorted(PUBLISHED_COMPLETION_STATES)}"
            )
        # The record and the declaration differ only while a release that
        # completes its own Store sits between its two publications (ADR 0037).
        # Anything else -- a two-id child whose record claims an Observed-Only
        # Store, say -- contradicts the bundle, so it is refused rather than
        # rendered as a pending completion.
        if recorded != declared and not is_completion_pending(bundle, recorded):
            raise ValueError(
                f"{store_id}: validation.yaml records observed.completion_state "
                f"{recorded!r} but the bundle declares "
                f"{declared!r}, and only a release that completes "
                "its own Store can have an Observed-Only Store published under its id"
            )
        return str(recorded)
    if bundle.completes_own_store and isinstance(observed, dict) and observed:
        # A record that records a publication but predates #307 wrote no
        # `completion_state`. ADR 0037's one amendment lets an accepted
        # `observed_only` bundle gain a `complete` block, so such a bundle can
        # declare `reference_completed` while its published Store is still the
        # Observed-Only one. No `register` on `dev` ever wrote a field-less
        # record for a completed single-id Store: #304 and #307 land together.
        # Reporting the declaration would claim a completed Store that does not
        # exist, so the record's own publication is what the row says.
        return "observed_only"
    # Two-id children and Observed-Only releases published before #307: the
    # declaration is the state their Store was published in.
    return declared


def is_buildable(bundle: Bundle) -> bool:
    """Return whether the release workflow may build this bundle (`BUILDABLE_STATUSES`)."""
    return bundle.status in BUILDABLE_STATUSES


def build_refusal(bundle: Bundle) -> str | None:
    """Why the release workflow must not build this bundle, or None when it may."""
    if is_buildable(bundle):
        return None
    status = bundle.status
    if status not in VALID_STATUSES:
        return (
            f"{bundle.store_id} has no valid Release Status ({status!r}); "
            "`pixi run bundle-check` names the problem."
        )
    if "accepted" in LEGAL_STATUS_TRANSITIONS[status]:
        return (
            f"{bundle.store_id} has Release Status {status!r}. To accept it, review it, "
            f"then set `status: accepted` and `accepted_at` in {bundle.root / 'release.yaml'}, "
            "check it with `pixi run bundle-check`, and commit the change."
        )
    return (
        f"{bundle.store_id} has Release Status {status!r}, which never returns to 'accepted'; "
        "a replacement is a new Store Release."
    )


def partition_buildable(bundles: Iterable[Bundle]) -> tuple[list[Bundle], list[str]]:
    """Split bundles into those the release workflow may build and a refusal for each other one."""
    buildable: list[Bundle] = []
    refusals: list[str] = []
    for b in bundles:
        refusal = build_refusal(b)
        if refusal is None:
            buildable.append(b)
        else:
            refusals.append(refusal)
    return buildable, refusals


def refuse_unbuildable(bundles: Iterable[Bundle]) -> None:
    """Raise `NotBuildableError` naming every bundle the release workflow must not build."""
    _, refusals = partition_buildable(bundles)
    if refusals:
        listed = "\n".join(f"  {refusal}" for refusal in refusals)
        raise NotBuildableError(
            "Refusing to run: only a bundle with Release Status "
            f"{', '.join(sorted(BUILDABLE_STATUSES))} is built (#247):\n{listed}\n"
            "Nothing was written."
        )


@dataclass(frozen=True)
class ToleratedGap:
    """Errors ``check()`` tolerated rather than reporting on its primary channel.

    ``count`` is how many individual error strings were suppressed; ``detail``
    names what they were; ``citation`` is the issue (or status) that justifies
    tolerating them. One record per release, aggregated rather than per-error,
    so the disclosure is a count a reviewer can quote -- "70 blank required
    Analysis values" -- not a 70-line echo of the exemption (issue #142).
    """

    store_id: str
    count: int
    detail: str
    citation: str


class CheckResult(list[str]):
    """``check()``'s two return channels: errors plus tolerated suppressions.

    A ``list`` subclass so the primary channel stays a plain errors list and no
    existing caller that compares ``== []``, iterates, or tests membership
    breaks. ``.tolerated`` is the second channel -- a tuple of
    :class:`ToleratedGap` naming what ``check()`` deliberately did not report,
    so a caller can surface the gap instead of a clean ``[]`` silently erasing
    it (issue #142).
    """

    def __init__(
        self,
        errors: Iterable[str] = (),
        tolerated: Iterable[ToleratedGap] = (),
    ) -> None:
        super().__init__(errors)
        self.tolerated = tuple(tolerated)

    def __repr__(self) -> str:
        return (
            f"CheckResult(errors={list(self)!r}, tolerated={self.tolerated!r})"
        )


def _column_values(
    table: opengwasdb_analyses.AnalysesTable, column: str
) -> list[str] | None:
    """Return complete raw values, or ``None`` when the column is sparse."""
    if column not in table.fieldnames or not table.rows:
        return None
    values = [row.get(column, "") for row in table.rows]
    if any(not isinstance(value, str) or not value.strip() for value in values):
        return None
    return values


def _collapse_identifier(
    table: opengwasdb_analyses.AnalysesTable, column: str
) -> str:
    values = _column_values(table, column)
    if values is None:
        return "NA"
    distinct = tuple(dict.fromkeys(values))
    if len(distinct) == 1:
        return distinct[0]
    return f"mixed ({len(distinct)})"


def _quantity(column: str, raw: str) -> Decimal:
    """One value of a quantity column as a finite number, or a ``ValueError`` naming it: the one rule for every reader."""
    try:
        number = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"cannot summarise non-numeric {column} value {raw!r}") from exc
    if not number.is_finite():
        raise ValueError(f"cannot summarise non-finite {column} value {raw!r}")
    return number


def _collapse_quantity(
    table: opengwasdb_analyses.AnalysesTable, column: str
) -> str:
    values = _column_values(table, column)
    if values is None:
        return "NA"
    distinct = tuple(dict.fromkeys(values))
    if len(distinct) == 1:
        return distinct[0]

    parsed = [(_quantity(column, raw), raw) for raw in distinct]

    minimum = min(parsed, key=lambda item: item[0])[1]
    maximum = max(parsed, key=lambda item: item[0])[1]
    return f"{minimum}-{maximum}"


def _collapse_url(table: opengwasdb_analyses.AnalysesTable, column: str) -> str:
    values = _column_values(table, column)
    if values is None:
        return "NA"
    distinct = tuple(dict.fromkeys(values))
    if len(distinct) == 1:
        return distinct[0]

    parsed = [urlsplit(value) for value in distinct]
    for raw, parts in zip(distinct, parsed, strict=True):
        if not parts.scheme or not parts.netloc:
            raise ValueError(f"cannot summarise invalid {column} URL {raw!r}")

    authorities = {(parts.scheme.lower(), parts.netloc.lower()) for parts in parsed}
    if len(authorities) != 1:
        return f"mixed ({len(distinct)})"

    first = parsed[0]
    path_parts = [parts.path.split("/") for parts in parsed]
    common: list[str] = []
    for components in zip(*path_parts, strict=False):
        if len(set(components)) != 1:
            break
        common.append(components[0])

    common_path = "/".join(common)
    # A common path component without a trailing slash may be a whole file
    # (for example URLs differing only by query). Otherwise publish a directory
    # prefix, never a partial filename.
    if any(parts.path != common_path for parts in parsed):
        common_path = common_path.rstrip("/") + "/"
    return urlunsplit((first.scheme, first.netloc, common_path or "/", "", ""))


def partition_membership(
    table: opengwasdb_analyses.AnalysesTable,
) -> tuple[list[Mapping[str, str]], list[Mapping[str, str]]]:
    """Split ``analyses.tsv`` rows into (admitted, excluded) using one strict parse.

    ``exclude_from_build`` is the registry-only admission column (ADR 0025).
    This is the same classifier the build-manifest materialiser uses, so a
    review view cannot count a row as admitted that the builder would refuse.
    """
    admitted: list[Mapping[str, str]] = []
    excluded: list[Mapping[str, str]] = []
    for row_index, row in enumerate(table.rows):
        analysis_id = (row.get("analysis_id") or "").strip()
        if classify_exclusion(row.get(EXCLUDE_COLUMN), row_index, analysis_id):
            excluded.append(row)
        else:
            admitted.append(row)
    return admitted, excluded


def admitted_rows(bundle: Bundle) -> list[Mapping[str, str]]:
    """The admitted rows of ``analyses.tsv``, every cell as written, from the one strict parse that admits them.

    For a reader that needs the rows as well as membership (the licence listing, #647):
    one read of the manifest, not :func:`membership_ids` and a second pass.
    """
    from opengwasdb.model import analyses as opengwasdb_analyses
    return partition_membership(record_files.read_with(opengwasdb_analyses.read_analyses, bundle.analyses_path))[0]


def membership_ids(bundle: Bundle) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(admitted analysis_ids, excluded analysis_ids)`` from ``analyses.tsv``.

    Reads only the bundle's membership table, never a Store or Release
    Artifact (ADR 0023): the registry owns intended and admitted membership;
    what was actually built is a separate evidence channel.
    """
    from opengwasdb.model import analyses as opengwasdb_analyses
    table = record_files.read_with(opengwasdb_analyses.read_analyses, bundle.analyses_path)
    admitted, excluded = partition_membership(table)
    admitted_ids = tuple((row.get("analysis_id") or "").strip() for row in admitted)
    excluded_ids = tuple((row.get("analysis_id") or "").strip() for row in excluded)
    return admitted_ids, excluded_ids


def summarise(bundle: Bundle) -> dict[str, str | int]:
    """Derive a Store Release summary solely from its Analysis membership.

    The function reads ``analyses.tsv`` and no Store or Release Artifact. It
    preserves absence as ``NA`` and raw constant values verbatim; it never
    substitutes metadata from ``release.yaml`` or a Build Recipe.

    Membership counts are separated rather than collapsed: ``n_manifest`` is
    every manifest row, ``n_admitted`` the rows that pass the
    ``exclude_from_build`` admission column, and ``n_excluded`` the rest.
    ``n_analyses`` is the admitted count -- the Store's membership -- so a
    derived view never presents an excluded manifest row as a built Analysis
    (issue #217). ``n_manifest`` is a *selection* count, not the intended Source
    Inventory size, and is named separately from ``n_admitted`` for that reason.
    """
    from opengwasdb.model import analyses as opengwasdb_analyses
    table = record_files.read_with(opengwasdb_analyses.read_analyses, bundle.analyses_path)
    admitted, excluded = partition_membership(table)
    summary: dict[str, str | int] = {
        "n_manifest": len(table.rows),
        "n_admitted": len(admitted),
        "n_excluded": len(excluded),
        "n_analyses": len(admitted),
    }
    for column in _IDENTIFIER_SUMMARY_COLUMNS:
        summary[column] = _collapse_identifier(table, column)
    summary["sample_size"] = _collapse_quantity(table, "sample_size")
    summary["source_url"] = _collapse_url(table, "source_url")
    return summary


def manifest_summary(bundle: Bundle) -> dict[str, Any]:
    """What a Release Manifest holds, over its built rows only (og-dev-hub#16).

    Reads ``analyses.tsv`` and no Store, as :func:`summarise` does, and splits it
    with :func:`partition_membership`, so an ``exclude_from_build`` audit row is in
    no figure but ``n_excluded``. Returns:

    - ``n_built`` and ``n_excluded``: the row counts;
    - ``median_sample_size`` over the built rows whose ``sample_size`` is a number
      (``None`` when no built row has one, or there is no column), with
      ``n_with_sample_size`` the rows that had one;
    - ``n_unparseable_sample_size``: built rows with a non-blank value the quantity
      rule (:func:`_quantity`, the one :func:`summarise` uses) refuses. They are
      counted, never dropped silently, and never an error;
    - ``ancestry``: the built rows per ``assigned_ancestry``, an empty value as
      ``unassigned`` (``None`` when the column is absent).

    A malformed ``exclude_from_build`` raises ``ValueError``, as :func:`summarise` does.
    """
    from opengwasdb.model import analyses as opengwasdb_analyses

    table = record_files.read_with(opengwasdb_analyses.read_analyses, bundle.analyses_path)
    built, excluded = partition_membership(table)
    sizes: list[Decimal] = []
    unparseable = 0
    for row in built:
        raw = (row.get("sample_size") or "").strip()
        if not raw:
            continue
        try:
            sizes.append(_quantity("sample_size", raw))
        except ValueError:
            unparseable += 1
    ancestry: dict[str, int] | None = None
    if "assigned_ancestry" in table.fieldnames:
        counts: dict[str, int] = {}
        for row in built:
            code = (row.get("assigned_ancestry") or "").strip() or "unassigned"
            counts[code] = counts.get(code, 0) + 1
        ancestry = dict(sorted(counts.items()))
    median = None
    if sizes:
        ordered = sorted(sizes)
        middle = len(ordered) // 2
        value = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
        median = int(value) if value == value.to_integral_value() else float(value)
    return {
        "n_built": len(built),
        "n_excluded": len(excluded),
        "median_sample_size": median,
        "n_with_sample_size": len(sizes),
        "n_unparseable_sample_size": unparseable,
        "ancestry": ancestry,
    }


class _BuildRecipeLoader(yaml.SafeLoader):
    """Refuse duplicate CPRA declarations before the recipe maps are constructed."""

    @staticmethod
    def _named_values(node: yaml.MappingNode, name: str) -> list[yaml.Node]:
        return [
            value for key, value in node.value
            if key.tag == "tag:yaml.org,2002:str" and key.value == name
        ]

    def _merged_mapping(self, node: yaml.MappingNode) -> yaml.MappingNode:
        if not any(key.tag == "tag:yaml.org,2002:merge" for key, _ in node.value):
            return node
        merged = deepcopy(node)
        self.flatten_mapping(merged)
        return merged

    def _mapping_branches(self, node: yaml.Node, name: str) -> list[yaml.Node]:
        if not isinstance(node, yaml.MappingNode):
            return []
        branches = self._named_values(node, name)
        if branches:
            return branches

        # Match SafeLoader's merge order while retaining the raw definitions
        # from the selected source. Later merge clauses take precedence.
        # Within one merge sequence, earlier sources take precedence.
        for key, source in reversed(node.value):
            if key.tag != "tag:yaml.org,2002:merge":
                continue
            mappings = source.value if isinstance(source, yaml.SequenceNode) else (source,)
            for mapping in mappings:
                branches = self._mapping_branches(mapping, name)
                if branches:
                    return branches
        return []

    def _check_options(self, phase: str, options: yaml.Node, repeated: str | None) -> None:
        if not isinstance(options, yaml.MappingNode):
            return
        seen: set[str] = set()
        for key, _ in self._merged_mapping(options).value:
            if key.tag != "tag:yaml.org,2002:str":
                continue
            flag = normalize_option_key(key.value).split("=", 1)[0]
            if flag not in CPRA_REFERENCE_FLAGS:
                continue
            if repeated is not None:
                raise yaml.constructor.ConstructorError(
                    None, None, f"build.yaml repeats {repeated} with CPRA pins", key.start_mark
                )
            if flag in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"{phase}.options repeats CPRA pin --{flag}", key.start_mark
                )
            seen.add(flag)

    def construct_document(self, node: yaml.Node) -> Any:
        for phase in sorted(STORE_PRODUCING_STEPS):
            phases = self._mapping_branches(node, phase)
            for block in phases:
                options = self._mapping_branches(block, "options")
                repeated = phase if len(phases) > 1 else None
                if repeated is None and len(options) > 1:
                    repeated = f"{phase}.options"
                for branch in options:
                    self._check_options(phase, branch, repeated)
        return super().construct_document(node)


#: The loader a bundle document is read with unless a caller names its own: PyYAML's safe loader on
#: libyaml's parser where PyYAML is built with it, which reads OGS-00009's 3.3 MB Validation Record
#: about ten times faster (#643). It constructs with PyYAML's own `SafeConstructor`, so a document reads
#: as it does with `yaml.SafeLoader`; a document libyaml refuses is read again by the pure-Python
#: parser, so a malformed one is reported in its words (`_read_yaml`).
BUNDLE_YAML_LOADER: type[Any] = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _read_yaml(path: Path, *, loader: type[Any] | None = None) -> dict[str, Any] | None:
    """Read a mapping document, recording all read/shape failures as data."""
    try:
        if path.is_symlink():
            return {"__read_error__": "bundle documents must not be symbolic links"}
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8") as handle:
            document = yaml.load(handle, Loader=loader or BUNDLE_YAML_LOADER)
    except yaml.YAMLError as exc:
        if loader is None and BUNDLE_YAML_LOADER is not yaml.SafeLoader:
            return _read_yaml(path, loader=yaml.SafeLoader)
        return {"__yaml_error__": str(exc)}
    except (OSError, UnicodeError) as exc:
        return {"__read_error__": f"{type(exc).__name__}: {exc}"}

    if document is None:
        return {}
    if not isinstance(document, dict):
        return {
            "__document_error__":
                f"expected a YAML mapping, got {type(document).__name__}"
        }
    return document


def load(store_id: str, registry_root: Path | str | None = None) -> Bundle:
    """Load registry files for one Release Bundle; never open its Store."""
    if registry_root is not None:
        candidate = Path(registry_root)
        root = candidate if candidate.name == store_id else candidate / store_id
    else:
        candidates = (
            Path("stores") / store_id,
            REPO_ROOT / "stores" / store_id,
            Path.cwd() / store_id,
            Path.cwd(),
        )
        root = next(
            (
                candidate
                for candidate in candidates
                if candidate.is_dir()
                and (candidate / "release.yaml").is_file()
            ),
            Path("stores") / store_id,
        )

    return Bundle(
        store_id=store_id,
        root=root,
        release=_read_yaml(root / "release.yaml") or {},
        build=_read_yaml(root / "build.yaml", loader=_BuildRecipeLoader) or {},
        analyses_path=record_files.stored(root / "analyses.tsv"),
        validation=_read_yaml(root / "validation.yaml"),
        **_carried_file(root, SPARSE_REGIONS_SIDECAR),
        **_carried_file(root, NOT_IMPUTED_SIDECAR, "not_imputed"),
    )


def _document_errors(
    document: object, filename: str
) -> tuple[Mapping[str, Any] | None, list[str]]:
    if not isinstance(document, Mapping):
        return None, [
            f"{filename} must contain a mapping, got {type(document).__name__}"
        ]
    if not document:
        return document, [f"{filename} is missing or empty"]
    if "__yaml_error__" in document:
        return None, [f"{filename} is malformed YAML: {document['__yaml_error__']}"]
    if "__read_error__" in document:
        return None, [f"{filename} could not be read: {document['__read_error__']}"]
    if "__document_error__" in document:
        return None, [f"{filename} {document['__document_error__']}"]
    return document, []


def _is_missing(document: Mapping[str, Any], key: str) -> bool:
    value = document.get(key)
    return value is None or value == ""


def _check_identity(bundle: Bundle) -> list[str]:
    errors: list[str] = []
    if not is_valid_store_id(bundle.store_id):
        errors.append(
            f"malformed store_id {bundle.store_id!r}: must match pattern "
            "'OGS-\\d{5}' (ADR 0022)"
        )

    root = Path(bundle.root)
    try:
        if root.is_symlink():
            errors.append(f"store directory {root} must not be a symbolic link")
        elif not root.is_dir():
            errors.append(f"store directory {root} does not exist")
        elif root.name != bundle.store_id:
            errors.append(
                f"store_id {bundle.store_id!r} does not match directory name "
                f"{root.name!r}"
            )
    except OSError as exc:
        errors.append(f"store directory {root} could not be inspected: {exc}")
    return errors


#: ``release.yaml`` ``shared_hybrid: {ancestry: <one superpopulation>}`` (ADR 0046 §1): the
#: Store is a shared Hybrid, whose Increments may take Analyses from several Source
#: Collections. A bundle without it keeps the one-source rule, whatever a config says.
SHARED_HYBRID_KEY: str = "shared_hybrid"


def shared_hybrid_ancestry(bundle: Bundle) -> str | None:
    """The one ancestry a shared Hybrid's ``release.yaml`` declares, or ``None`` for any other Store."""
    value = bundle.release.get(SHARED_HYBRID_KEY)
    if isinstance(value, Mapping) and value.get("ancestry") in SUPERPOPULATIONS:
        return value["ancestry"]
    return None


def _check_shared_hybrid(bundle: Bundle) -> list[str]:
    """A shared Hybrid declaration names one ancestry, on a Hybrid, and the policy it pins (ADR 0046 §1, §2).

    ``policy_digest`` is the shared policy every Source Collection's rows must meet: the
    digest of the reviewed config's ``shared_policy`` when the Store was declared shared. A
    Store made shared keeps it in its receipt too; one declared shared afterwards has only this.
    """
    if SHARED_HYBRID_KEY not in bundle.release:
        return []
    value = bundle.release[SHARED_HYBRID_KEY]
    where = f"{bundle.store_id}: release.yaml {SHARED_HYBRID_KEY}"
    errors = []
    if not (isinstance(value, Mapping) and set(value) == {"ancestry", "policy_digest"}):
        errors.append(f"{where} must be {{ancestry: <one superpopulation>, policy_digest: <sha256 of the shared "
                      f"policy>}}, not {value!r}")
    elif not (isinstance(value["policy_digest"], str) and re.fullmatch(r"[0-9a-f]{64}", value["policy_digest"])):
        errors.append(f"{where}.policy_digest {value['policy_digest']!r} is not a sha256: it pins the admission policy "
                      "every Source Collection's rows meet (ADR 0046 §2)")
    elif value["ancestry"] not in SUPERPOPULATIONS:
        errors.append(
            f"{where}.ancestry is {value['ancestry']!r}: a shared Hybrid has one ancestry, one of "
            f"{', '.join(SUPERPOPULATIONS)}, so a multi-ancestry Store is not shared (ADR 0046 §1)"
        )
    if bundle.layout != "hybrid":
        errors.append(f"{where}: only a Hybrid may be shared, and build.yaml layout is {bundle.layout!r}")
    return errors


def _check_release(bundle: Bundle) -> list[str]:
    release, errors = _document_errors(bundle.release, "release.yaml")
    if release is None:
        return errors

    if release.get("store_id") != bundle.store_id:
        errors.append(
            f"release.yaml store_id {release.get('store_id')!r} does not match "
            f"bundle store_id {bundle.store_id!r}"
        )
    for key in RELEASE_REQUIRED_KEYS:
        if _is_missing(release, key):
            errors.append(f"release.yaml is missing required key: {key!r}")

    # `association_coverage` is a checked vocabulary rather than free text: the
    # catalog shows it and counts by it, so an unknown or non-string value is
    # refused as written instead of being stored (ADR 0040, #341).
    coverage = release.get("association_coverage")
    if "association_coverage" in release and not (
        isinstance(coverage, str) and coverage in ASSOCIATION_COVERAGES
    ):
        errors.append(
            f"release.yaml association_coverage {coverage!r} is not one of "
            f"{', '.join(ASSOCIATION_COVERAGES)}"
        )

    status = release.get("status")
    if status is not None and status not in VALID_STATUSES:
        errors.append(
            f"release.yaml has invalid status {status!r}; expected one of "
            f"{sorted(VALID_STATUSES)}"
        )

    # `trial` marks a Trial Store Release, which the Analysis Catalog's serving
    # policy must be able to exclude exactly (#321). Only a YAML boolean is
    # accepted: the loader follows YAML 1.1, so unquoted `trial: yes` is already
    # `True`, while a quoted `trial: "yes"` is a string and `trial: 1` a number.
    # Both of those are refused rather than read as `true` or `false`: either
    # reading would serve a Trial Store Release, or hide one.
    if "trial" in release and not isinstance(release["trial"], bool):
        errors.append(
            f"release.yaml trial must be a boolean true or false, got "
            f"{release['trial']!r}"
        )

    # `superseded_by` is the successor a reader of an old identifier is sent to
    # (#323), so it is a fact only a `superseded` release can state, and one it
    # must state. Whether the successor is registered is a registry question the
    # Release Lineage stage answers (#321).
    superseded_by = release.get("superseded_by")
    if status == "superseded" and superseded_by in (None, ""):
        errors.append(
            "release.yaml status is 'superseded' but superseded_by does not name "
            "the Store Release that replaced it"
        )
    elif superseded_by not in (None, "") and status != "superseded":
        errors.append(
            f"release.yaml superseded_by {superseded_by!r} is only allowed on a "
            f"'superseded' Release Status, not {status!r}"
        )

    generator = release.get("generator")
    if generator is not None:
        if not isinstance(generator, Mapping):
            errors.append("release.yaml generator must be a mapping")
        else:
            commands = generator.get("commands")
            if commands is None:
                errors.append(
                    "release.yaml generator is missing required key: 'commands'"
                )
            elif not isinstance(commands, list) or not commands or not all(
                isinstance(command, str) and command.strip() for command in commands
            ):
                errors.append(
                    "release.yaml generator commands must be a non-empty list "
                    "of non-empty strings"
                )
        version = generator.get("version") if isinstance(generator, Mapping) else None
        if isinstance(version, str) and version.startswith("sha256:"):
            checksum = version.removeprefix("sha256:")
            if not _is_valid_hex(checksum, 64):
                errors.append(
                    "release.yaml generator version has invalid sha256 checksum: "
                    f"{checksum!r}"
                )

    source_snapshot = release.get("source_snapshot")
    if source_snapshot is not None and not isinstance(source_snapshot, Mapping):
        errors.append("release.yaml source_snapshot must be a mapping")
    elif isinstance(source_snapshot, Mapping):
        checksum = source_snapshot.get("manifest_sha256")
        if checksum is not None and not _is_valid_hex(checksum, 64):
            errors.append(
                "release.yaml source_snapshot manifest_sha256 is invalid hex "
                f"sha256: {checksum!r}"
            )

    return errors


def _check_indexed_subsets(build: Mapping[str, Any]) -> list[str]:
    """Validate optional `indexed_subsets` declarations without any resource I/O.

    Shape and vocabulary only: names, required string fields, checksum syntax,
    uniqueness, and the Ragged refusal. Whether the declared `resource_id`
    resolves to the maintained resource, and whether the list's bytes match the
    declared checksum, are runtime facts the release entry point checks before a
    build (`ogstores.resources`); `check()` never opens a resource or a Store.
    """
    errors: list[str] = []
    if INDEXED_SUBSETS_KEY not in build:
        return errors
    raw = build.get(INDEXED_SUBSETS_KEY)
    if raw is None:
        return [
            f"build.yaml {INDEXED_SUBSETS_KEY} must be a list of declarations, "
            "not null; omit the key to declare none"
        ]
    if not isinstance(raw, list):
        return [
            f"build.yaml {INDEXED_SUBSETS_KEY} must be a list of declarations, "
            f"not {type(raw).__name__}"
        ]
    if not raw:
        return errors

    layout = build.get("layout")
    if layout not in INDEXED_SUBSET_LAYOUTS:
        errors.append(
            f"build.yaml {INDEXED_SUBSETS_KEY} may be declared only for "
            f"{sorted(INDEXED_SUBSET_LAYOUTS)} layout, not {layout!r}"
        )

    allowed = set(INDEXED_SUBSET_REQUIRED_KEYS) | set(INDEXED_SUBSET_OPTIONAL_KEYS)
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"build.yaml {INDEXED_SUBSETS_KEY}[{index}]"
        if not isinstance(entry, Mapping):
            errors.append(f"{where} must be a mapping")
            continue

        unknown = sorted(set(entry) - allowed)
        if unknown:
            errors.append(
                f"{where} has unknown key(s) {unknown}; allowed keys are "
                f"{sorted(allowed)}"
            )
        for key in INDEXED_SUBSET_REQUIRED_KEYS:
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{where} requires a non-empty string {key!r}")

        name = entry.get("name")
        if isinstance(name, str) and name.strip():
            if not is_valid_indexed_subset_name(name):
                errors.append(
                    f"{where} name {name!r} must match "
                    f"{INDEXED_SUBSET_NAME_RE.pattern} and contain no '..'"
                )
            elif name in seen:
                errors.append(f"{where} duplicates subset name {name!r}")
            else:
                seen.add(name)

        checksum = entry.get("checksum")
        if checksum is not None and not _is_valid_hex(checksum, 64):
            errors.append(
                f"{where} checksum must be a 64-character hex sha256, "
                f"got {checksum!r}"
            )

        options = entry.get("options")
        if options is not None:
            if not isinstance(options, Mapping):
                errors.append(f"{where} options must be a mapping")
            else:
                reserved = reserved_options(options, INDEXED_SUBSET_RESERVED_OPTION_KEYS)
                if reserved:
                    errors.append(
                        f"{where} options must not set {reserved}; variant_list and "
                        "reference_assembly are the declaration's own verified inputs"
                    )
                elif "overwrite" in options:
                    errors.append(
                        f"{where} options must not set 'overwrite'; a Release Bundle "
                        "declares a named subset to build, not to replace in place"
                    )
                else:
                    unrenderable = unrenderable_options(options)
                    if unrenderable:
                        errors.append(
                            f"{where} options must give a value for {unrenderable} "
                            "that renders as CLI tokens: a string, number or bool, or "
                            "a non-empty list of them. A mapping would be passed as "
                            "its own repr, and null or an empty list as nothing"
                        )

    return errors


def _check_build(bundle: Bundle) -> list[str]:
    build, errors = _document_errors(bundle.build, "build.yaml")
    if build is None:
        return errors

    if build.get("store_id") != bundle.store_id:
        errors.append(
            f"build.yaml store_id {build.get('store_id')!r} does not match "
            f"bundle store_id {bundle.store_id!r}"
        )
    for key in BUILD_REQUIRED_KEYS:
        if _is_missing(build, key):
            errors.append(f"build.yaml is missing required key: {key!r}")

    layout = build.get("layout")
    if layout is not None and layout not in {"dense", "ragged", "hybrid"}:
        errors.append(
            f"build.yaml has invalid layout {layout!r}; expected 'dense', "
            "'ragged', or 'hybrid'"
        )

    completion_state = build.get("completion_state")
    if completion_state is not None and completion_state not in {
        "observed_only",
        "reference_completed",
    }:
        errors.append(
            f"build.yaml has invalid completion_state {completion_state!r}; "
            "expected 'observed_only' or 'reference_completed'"
        )

    block_name = "complete" if completion_state == "reference_completed" else "build"
    block = build.get(block_name)
    release = bundle.release if isinstance(bundle.release, Mapping) else {}
    # A Dense or Hybrid Store has a cell for every (variant, Analysis), so a
    # missing cell there already means the source did not report the
    # association: `gwas` is the only coverage such a release can carry, and
    # both builders refuse any other value (opengwas/opengwasdb#298). The
    # registry states the same rule where a release is declared, so a wrong
    # bundle is refused by `check()`, before a build reaches the builder.
    declared_coverage = release.get("association_coverage")
    if (
        layout in DENSE_COMPONENT_ONLY_GWAS_COVERAGE
        and isinstance(declared_coverage, str)
        and declared_coverage in ASSOCIATION_COVERAGES
        and declared_coverage != "gwas"
    ):
        errors.append(
            f"release.yaml association_coverage {declared_coverage!r} is not 'gwas': "
            f"a {layout} Store Release has a cell for every (variant, Analysis), so "
            "it can carry only 'gwas' (opengwas/opengwasdb#298)"
        )
    if completion_state == "reference_completed" and not release.get("derived_from"):
        # One id, published twice (ADR 0037): the build phase publishes the
        # Observed-Only Store that the completion phase then completes.
        for name in ("build", "complete"):
            phase_block = build.get(name)
            if not isinstance(phase_block, Mapping):
                errors.append(
                    f"build.yaml for a reference_completed release with no derived_from "
                    f"must declare a {name!r} mapping: it builds and publishes its own "
                    "Observed-Only Store, then completes it (ADR 0037)"
                )
            elif _is_missing(phase_block, "command"):
                errors.append(f"build.yaml {name} block is missing required key: 'command'")
    elif completion_state in {"observed_only", "reference_completed"}:
        if not isinstance(block, Mapping):
            errors.append(
                f"build.yaml for {completion_state} release must declare "
                f"a {block_name!r} mapping"
            )
        elif _is_missing(block, "command"):
            errors.append(f"build.yaml {block_name} block is missing required key: 'command'")

    try:
        declared_reference_pins(bundle, block_name)
    except ValueError as exc:
        errors.append(f"build.yaml {exc}")

    post = build.get("post")
    if post is not None and not isinstance(post, Mapping):
        errors.append("build.yaml post must be a mapping")
    elif post is not None:
        errors.extend(_check_clumps(post))
    if "artifacts" in build:
        errors.append(
            "build.yaml must not declare 'artifacts'; the artifact root is "
            "deployment configuration resolved by paths.artifact_root() (issue #126)"
        )

    errors.extend(_check_indexed_subsets(build))

    # 908797f made the BESD prefix a frozen bundle provenance fact. Validate
    # the value, but deliberately do not stat the external BESD artifacts.
    command = block.get("command") if isinstance(block, Mapping) else None
    if command == besd_sources.BESD_COMMAND:
        release = bundle.release if isinstance(bundle.release, Mapping) else {}
        options = block.get("options")
        errors.extend(besd_sources.problems(release.get("source_snapshot"), options if isinstance(options, Mapping) else {}))

    return errors


def _phase_reference_pins(bundle: Bundle, phase: str) -> dict[str, str]:
    block = bundle.build.get(phase)
    options = block.get("options") if isinstance(block, Mapping) else None
    if not isinstance(options, Mapping):
        return {}

    pins: dict[str, str] = {}
    for key, value in options.items():
        flag, inline, _ = normalize_option_key(key).partition("=")
        if flag not in CPRA_REFERENCE_FLAGS:
            continue
        if inline or flag in pins or not isinstance(value, str) or not value.strip():
            raise ValueError(f"{phase}.options must set --{flag} once as a non-empty path")
        pins[flag] = value
    if pins:
        for flag in CPRA_REFERENCE_FLAGS:
            if flag not in pins:
                raise ValueError(f"{phase}.options must declare --{flag} for a CPRA recipe")
    return {flag: pins[flag] for flag in CPRA_REFERENCE_FLAGS if flag in pins}


def declared_reference_pins(bundle: Bundle, phase: str) -> dict[str, str]:
    """The writer's explicit CPRA references, also used by its validation step (#572)."""
    pins = _phase_reference_pins(bundle, phase)
    if phase == "complete" and isinstance(bundle.release, Mapping) and bundle.completes_own_store:
        build_pins = _phase_reference_pins(bundle, "build")
        for flag in CPRA_REFERENCE_FLAGS:
            if pins.get(flag) != build_pins.get(flag):
                raise ValueError(
                    f"complete.options must explicitly set --{flag} to the same path "
                    "as build.options for same-ID reference completion"
                )
    return pins


CLUMP_LD_STORE_FLAGS = {
    "ld_stores": "--ld-store",
    "ld_stores_y": "--ld-store-y",
    "ld_stores_mt": "--ld-store-mt",
}


def ld_store_mapping_problem(value: Any, key: str = "ld_stores") -> str | None:
    """Why `value` is not an LD Store mapping, or None when it is (#526).

    The one rule for the LD Store mapping, shared by the bundle check, the planner and the
    release config: a mapping from each Assigned Ancestry to the LD Store's path, both
    non-empty strings. Emptiness is the caller's to refuse (it depends on `post.clumps`).
    """
    if not isinstance(value, Mapping):
        return f"post.{key} is {value!r}; it maps an ancestry to an LD Store path"
    for ancestry, path in value.items():
        if not isinstance(ancestry, str) or not ancestry.strip() or not isinstance(path, str) or not path.strip():
            return f"post.{key} entry {ancestry!r}: {path!r}; both are non-empty strings (ANCESTRY: PATH)"
        if "=" in ancestry:
            return f"post.{key} ancestry {ancestry!r} contains '=' reserved by the CLI's ANCESTRY=PATH syntax"
    return None


def clump_ld_store_mapping_problems(post: Mapping[str, Any]) -> list[str]:
    """Validate each LD Store mapping and the ordinary entry needed by each Y or MT entry."""
    errors: list[str] = []
    ordinary = post.get("ld_stores", {})
    for key in CLUMP_LD_STORE_FLAGS:
        if key not in post:
            continue
        declared = post[key]
        problem = ld_store_mapping_problem(declared, key)
        if problem is not None:
            errors.append(problem)
        elif key != "ld_stores" and isinstance(ordinary, Mapping):
            missing = sorted(declared.keys() - ordinary.keys())
            if missing:
                errors.append(f"post.{key} requires an entry in post.ld_stores for {', '.join(missing)}")
    # Analyses with a blank assigned_ancestry are clumped as this ancestry (opengwasdb#566).
    unassigned = post.get("unassigned_ancestry")
    if unassigned is not None and not (isinstance(ordinary, Mapping) and unassigned in ordinary):
        errors.append(f"post.unassigned_ancestry {unassigned!r} has no entry in post.ld_stores")
    return errors


def _check_clumps(post: Mapping[str, Any]) -> list[str]:
    """`post.clumps` is a boolean when the key is present, and when true `post.ld_stores` maps ancestry to path (#526).

    Presence is checked, not non-null: `clumps: null` is malformed, as planning refuses it.
    The mapping is explicit recipe config and never defaulted.
    """
    errors: list[str] = []
    clumps = post.get("clumps", False)
    if not isinstance(clumps, bool):
        errors.append(f"build.yaml post.clumps is {clumps!r}; it is true or false")
    errors.extend(f"build.yaml {problem}" for problem in clump_ld_store_mapping_problems(post))
    if clumps is True and not post.get("ld_stores"):
        errors.append(
            "build.yaml post.clumps is true but post.ld_stores names no LD Store "
            "(ANCESTRY: PATH); the mapping is never defaulted"
        )
    return errors


#: Where `emit` stages a bundle before it checks it: `<registry>/.staging/<store>[.increment-<nnnn>]/<store>/`.
STAGING_DIRNAME: str = ".staging"


def registry_of(bundle: Bundle, registry_root: Path | str | None = None) -> Path:
    """The registry ``bundle`` belongs to, staged or not: ``registry_root`` when given (a bundle's own
    directory taken as its registry's), else its parent, or, for a bundle `emit` staged under
    ``<registry>/.staging/``, that registry. A staged bundle's parent is a staging folder, which
    holds no registry-wide file (the licence tables, #647)."""
    if registry_root is not None:
        root = Path(registry_root)
        return root.parent if root.name == bundle.store_id else root
    parent = Path(bundle.root).parent
    if parent.name == STAGING_DIRNAME:  # a whole bundle, staged at <registry>/.staging/<store>
        return parent.parent
    if parent.parent.name == STAGING_DIRNAME:  # an Increment, staged at <registry>/.staging/<x>/<store>
        return parent.parent.parent
    return parent


def _registry_directory(bundle: Bundle, registry_root: Path | str | None) -> Path:
    return registry_of(bundle, registry_root)


def _check_lineage(
    bundle: Bundle, registry_root: Path | str | None
) -> list[str]:
    """Check the `release.yaml` keys that must name a registered Release Bundle.

    `derived_from` names the parent this release derives from (ADR 0007) and
    `superseded_by` names the release that replaced it (#321). Both are store
    ids the registry has to hold, so both are resolved the same way, against the
    same registry root, instead of by two near-identical checks.
    """
    release = bundle.release if isinstance(bundle.release, Mapping) else {}
    errors: list[str] = []
    for field in ("derived_from", "superseded_by"):
        errors.extend(_check_registered_reference(bundle, release, field, registry_root))
    return errors


def _check_registered_reference(
    bundle: Bundle,
    release: Mapping[str, Any],
    field: str,
    registry_root: Path | str | None,
) -> list[str]:
    """Refuse a `release.yaml` value that names no registered Release Bundle."""
    referenced_id = release.get(field)

    # Absent is valid for both keys: a reference_completed release with no
    # derived_from completes its own Store (ADR 0037, and `_check_build` then
    # requires both of its phases' blocks), and most releases are never
    # superseded.
    if referenced_id in (None, ""):
        return []
    if not is_valid_store_id(referenced_id):
        return [
            f"{field} {referenced_id!r} is not a valid store_id "
            "(must match 'OGS-\\d{5}')"
        ]
    if referenced_id == bundle.store_id:
        return [f"{field} cannot reference itself: {referenced_id!r}"]

    referenced_root = _registry_directory(bundle, registry_root) / referenced_id
    try:
        registered = (
            not referenced_root.is_symlink()
            and referenced_root.is_dir()
            and not (referenced_root / "release.yaml").is_symlink()
            and (referenced_root / "release.yaml").is_file()
        )
    except OSError as exc:
        return [f"{field} {referenced_id!r} could not be resolved: {exc}"]
    if not registered:
        return [
            f"unresolvable {field} {referenced_id!r}: registered "
            "Release Bundle not found"
        ]

    referenced_release = _read_yaml(referenced_root / "release.yaml")
    if (
        not isinstance(referenced_release, Mapping)
        or referenced_release.get("store_id") != referenced_id
    ):
        return [
            f"unresolvable {field} {referenced_id!r}: its release.yaml "
            "does not declare the registered store_id"
        ]
    return []


def _check_previous_status(
    bundle: Bundle, previous_status: str | Bundle | None
) -> list[str]:
    if previous_status is None:
        return []
    if isinstance(previous_status, Bundle):
        previous_release = (
            previous_status.release
            if isinstance(previous_status.release, Mapping)
            else {}
        )
        before = previous_release.get("status")
    else:
        before = previous_status
    release = bundle.release if isinstance(bundle.release, Mapping) else {}
    after = release.get("status")
    if not isinstance(before, str) or not isinstance(after, str):
        return ["status transition requires string current and target statuses"]
    return validate_status_transition(before, after)


# The Validation Record verdicts that give Release Status `validated` (#195,
# decided 7 Oct 2026): warnings are non-blocking, so they stay in the record.
VALIDATED_RECORD_STATUSES: frozenset[str] = frozenset({"passed", "passed_with_warnings"})
#: The Validation Record's list of the effect-scale corrections the Store's releases carry, oldest
#: first (`correction_review`); the Catalog reads it too (#643).
EFFECT_SCALE_HISTORY: str = "effect_scale_corrections"
#: What a `divide_sd` Analysis's new scale is, in the words every reader is given: its SD is the one the
#: study's SEs imply, never the trait's own (opengwasdb ADR 0122, decision 15; #643).
DIVIDE_SD_WORDS: str = "per SD, estimated from the study's SEs"
#: What a `z_to_beta` Analysis's scale is, in the words every reader is given: its source held a
#: Z-score, whose per-SD beta and SE were estimated from each row's frequency and n (ADR 0046 §9;
#: #643). Taken from its repair record (`SOURCE_REPAIRS_SIDECAR`), never from its cells.
Z_TO_BETA_WORDS: str = "per SD, estimated from Z-scores"


def z_to_beta_ids(header: Sequence[str], body: Iterable[Sequence[str]]) -> list[str]:
    """The Analyses a `source_repairs.tsv` table records as read from a `z_to_beta` copy."""
    if "analysis_id" not in header or "repair" not in header:
        return []
    id_at, repair_at = header.index("analysis_id"), header.index("repair")
    return [row[id_at] for row in body if len(row) > max(id_at, repair_at) and row[repair_at] == "z_to_beta"]


def governing_rescales(bundle: Bundle) -> tuple[tuple[str, str], ...]:
    """Each (Analysis, basis) of the published effect-scale corrections that are of its current row, oldest first.

    A row that an Increment published after a correction is the Increment's: that correction was of the row it replaced
    (`increment.correction_placements`). ValueError where the Validation Record's history is malformed or cannot be placed.
    """
    from ogstores import correction_review, increment

    record = bundle.validation
    if not (isinstance(record, Mapping) and record.get(EFFECT_SCALE_HISTORY) is not None):
        return ()
    published, placed = increment.correction_placements(bundle, increment.load(bundle))
    since = increment.row_publications(published)
    found: list[tuple[str, str]] = []
    for entry, count in placed:
        items = entry.get("rescaled")
        if not isinstance(items, list):
            raise ValueError(f"validation.yaml's {EFFECT_SCALE_HISTORY} holds a correction whose rescaled Analyses are "
                             f"not a list: {items!r:.120}")
        for item in items:
            if not (isinstance(item, Mapping) and isinstance(item.get("analysis_id"), str)
                    and item.get("basis") in sorted(correction_review.RESCALE_BASES)):
                raise ValueError(f"validation.yaml's {EFFECT_SCALE_HISTORY} holds a rescaled Analysis without an "
                                 f"analysis_id and a known basis: {item!r:.120}")
            if since.get(item["analysis_id"], 0) <= count:
                found.append((item["analysis_id"], item["basis"]))
    return tuple(found)


#: The suffix of the release a release that completes its own Store publishes second (ADR 0037).
COMPLETED_RELEASE_SUFFIX: str = "-completed"


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def record_release_ids(bundle: Bundle, record: Mapping[str, Any]) -> list[str]:
    """The `release_id`s a Validation Record of `bundle` names, the published one first (#627).

    The record's own statements come first, and win: `observed.release_id`,
    then a rewrite's `rewrite.release_id` (ADR 0043), then the last
    Increment's (ADR 0045), then the last in-place addition's (ADR 0044). Each
    block's predecessor ids follow. Only a record that states none, written
    before #627 by a route that recorded nothing, is inferred: the plan then
    always passed the first identities, so `observed.completion_state` names
    the published one. A release that completes its own Store published its
    build phase first, under the id without `-completed`.
    `ogstores.release_identity` owns the identities; this is the one reader of
    a record, shared with the Analysis Catalog.
    """
    observed = record.get("observed") if isinstance(record.get("observed"), Mapping) else {}
    rewrite = record.get("rewrite") if isinstance(record.get("rewrite"), Mapping) else {}
    increments = [e for e in record.get("increments") or [] if isinstance(e, Mapping)]
    additions = [e for e in record.get("post_additions") or [] if isinstance(e, Mapping)]
    stated = [
        _text(observed.get("release_id")),
        _text(rewrite.get("release_id")),
        *(_text(e.get("release_id")) for e in reversed(increments)),
        *(_text(e.get("release_id")) for e in reversed(additions)),
    ]
    ids = [rid for rid in stated if rid]
    if not ids:
        state = observed.get("completion_state") or record.get("completion_state")
        if state == "reference_completed" and bundle.completes_own_store:
            ids.append(f"{bundle.store_id}{COMPLETED_RELEASE_SUFFIX}")
        else:
            ids.append(bundle.store_id)
    ids += [rid for rid in (_text(rewrite.get("source_release_id")),
                            *(_text(e.get("source_release_id")) for e in increments)) if rid]
    if bundle.completes_own_store:
        ids += [rid[: -len(COMPLETED_RELEASE_SUFFIX)] for rid in list(ids) if rid.endswith(COMPLETED_RELEASE_SUFFIX)]
    return list(dict.fromkeys(ids))


#: The `validator.name` of a record `register` writes: the engine's verdict on a built Store.
STORE_VALIDATOR_NAME = "opengwasdb validate"
#: The measurements a generator writes as null for the Store it has not built.
CANDIDATE_OBSERVED: frozenset[str] = frozenset({
    "format_version", "n_analyses", "n_variants", "n_associations", "store_bytes", "build_elapsed_s", "validate_status",
})
#: What only a record about a built Store carries at its top level.
_BUILT_STORE_BLOCKS: tuple[str, ...] = (
    "completion_state", "correction", "effect_scale_corrections", "increments", "post_additions", "recompletion",
    "replaced", "rewrite",
)


def is_candidate_record(record: Mapping[str, Any]) -> bool:
    """Whether a Validation Record describes a candidate, before any Store was built.

    A candidate's `status` can be `passed` too: it is the verdict on the
    evidence. Only the shape a generator emits counts: itself as the
    `validator`, not the engine, without a version, and every `CANDIDATE_OBSERVED`
    measurement present and null, with nothing else measured. Its `acceptance`
    block, when it has one, names only the declared completion reference;
    `register` writes a dated one. A record that states anything about a Store
    is never taken for a candidate's.
    """
    validator, observed, checks = (record.get(k) for k in ("validator", "observed", "checks"))
    acceptance = record.get("acceptance", {})
    if not (isinstance(validator, Mapping) and isinstance(observed, Mapping) and isinstance(acceptance, Mapping)):
        return False
    if not set(acceptance) <= {"completion_reference"}:
        return False
    name = validator.get("name")
    return (isinstance(name, str) and name not in ("", STORE_VALIDATOR_NAME) and validator.get("version") is None
            and set(observed) == CANDIDATE_OBSERVED and all(v is None for v in observed.values())
            and not (isinstance(checks, Mapping) and "store" in checks)
            and not any(k in record for k in _BUILT_STORE_BLOCKS))


def registered_release_id(bundle: Bundle) -> str | None:
    """The `release_id` the bundle's registered Validation Record published, or None when it served none (#627)."""
    record = bundle.validation
    if not isinstance(record, Mapping) or record.get("status") not in VALIDATED_RECORD_STATUSES:
        return None
    if is_candidate_record(record):
        return None
    return record_release_ids(bundle, record)[0]


def _check_validation(bundle: Bundle) -> list[str]:
    release = bundle.release if isinstance(bundle.release, Mapping) else {}
    status = release.get("status")
    if status not in {"built", "validated"}:
        return []
    validation, errors = _document_errors(bundle.validation, "validation.yaml")
    if validation is None:
        return errors
    validation_status = validation.get("status")
    allowed = {"not_run", "passed", "passed_with_warnings", "failed"}
    if validation_status not in allowed:
        errors.append(
            f"validation.yaml has invalid status {validation_status!r}; "
            f"expected one of {sorted(allowed)}"
        )
    elif status == "validated" and validation_status not in VALIDATED_RECORD_STATUSES:
        # opengwasdb validate passing, with or without warnings, is what makes
        # a release validated; a failed or never-run validate never does (#195).
        errors.append(
            f"release status 'validated' needs a validation.yaml status of "
            f"{' or '.join(sorted(VALIDATED_RECORD_STATUSES))}; got {validation_status!r}"
        )
    return errors


def _check_analysis_ids(
    bundle: Bundle, table: opengwasdb_analyses.AnalysesTable
) -> tuple[list[str], list[ToleratedGap]]:
    """Every row's ``analysis_id`` must be one path segment (issue #319), on one row only.

    Callers split ``<store_id>:<analysis_id>`` on ``:``, so the value may not
    contain it -- nor anything else that would make the id two segments or no
    filename: a space, ``/``, or a leading ``.``/``-``. Every row of the Release
    Manifest is judged, excluded ones included, because ``analysis_id`` is also
    the resolver's per-Analysis filename. The value is judged exactly as
    ``read_analyses`` returned it, never stripped or coerced, so an id padded
    with whitespace cannot pass here and then fail a client's split.

    OGS-00001 and OGS-00002 keep their ``<probe>::<tissue>`` ids, which an
    accepted bundle may not be edited to remove (ADR 0004), so their
    non-conforming values are disclosed on ``check()``'s second channel -- one
    record for the release, counting them -- rather than reported as errors.
    """
    if "analysis_id" not in table.fieldnames:
        # The shared schema already reports the missing required column; a
        # per-row echo of it here would only be noise.
        return [], []
    offending: list[tuple[int, str | None]] = []
    numbers: dict[str, list[int]] = {}
    for number, row in enumerate(table.rows, start=1):
        value = row.get("analysis_id")
        if not isinstance(value, str) or _ANALYSIS_ID_RE.fullmatch(value) is None:
            offending.append((number, value))
        if isinstance(value, str) and value:
            numbers.setdefault(value, []).append(number)
    # A Store holds an Analysis once, so its Release Manifest lists it once, an
    # excluded audit row included: a second row would leave the fold and the
    # build to choose between them (#643).
    repeated = [
        f"analysis_id {value!r} is on analyses.tsv rows "
        f"{', '.join(map(str, rows[:-1]))} and {rows[-1]}; a Release Manifest lists each Analysis once"
        for value, rows in numbers.items() if len(rows) > 1
    ]
    if not offending:
        return repeated, []
    if bundle.store_id in LEGACY_ANALYSIS_ID_RELEASES:
        return repeated, [
            ToleratedGap(
                store_id=bundle.store_id,
                count=len(offending),
                detail="analysis_id values containing ':'",
                citation="#319",
            )
        ]
    return [
        f"analysis_id {value!r} on analyses.tsv row {number} is not one path "
        "segment; an Analysis is addressed as <store_id>:<analysis_id>, split on "
        f"':', so analysis_id must match {_ANALYSIS_ID_RE.pattern}"
        for number, value in offending
    ] + repeated, []


def _check_record_files(bundle: Bundle) -> list[str]:
    """No table of the bundle is held both plain and zipped, whether or not anything reads it (ADR 0048)."""
    return [
        f"{packed.relative_to(bundle.root).as_posix()} is held beside its plain file; keep the right one"
        for packed in sorted(bundle.root.rglob(f"*{record_files.ZIPPED_SUFFIX}"))
        if os.path.lexists(record_files.plain(packed))
    ]


def _check_analyses(
    bundle: Bundle, analyses: Callable[[], opengwasdb_analyses.AnalysesTable]
) -> tuple[list[str], list[ToleratedGap]]:
    from opengwasdb.model import analyses as opengwasdb_analyses
    errors: list[str] = []
    tolerated: list[ToleratedGap] = []
    try:
        analyses_path = Path(bundle.analyses_path)
        if analyses_path.is_symlink():
            return [f"analyses file must not be a symbolic link: {analyses_path}"], []
        if not analyses_path.is_file():
            return [f"analyses file does not exist: {bundle.analyses_path}"], []
        table = analyses()
    except Exception as exc:
        return [f"failed to read analyses.tsv: {type(exc).__name__}: {exc}"], []

    for column in opengwasdb_analyses.RETIRED_ANALYSIS_COLUMNS:
        if column in table.fieldnames:
            errors.append(
                f"Store Release {bundle.store_id} analyses.tsv contains retired "
                f"Analysis column {column!r}"
            )

    analysis_id_errors, analysis_id_tolerated = _check_analysis_ids(bundle, table)
    errors.extend(analysis_id_errors)
    tolerated.extend(analysis_id_tolerated)

    # A Trait Ontology Mapping is an ontology term plus its trait label. It is
    # never a gene identifier with an authority name standing in for the label:
    # that asserts a gene is the Trait (issue #141). Empty is the correct
    # answer where no acceptable term exists. Each term of a list is checked,
    # and each term must be a CURIE (#286).
    if "trait_ontology_id" in table.fieldnames:
        for row in table.rows:
            analysis_id = row.get("analysis_id") or "<unknown analysis_id>"
            ontology_id = row.get("trait_ontology_id") or ""
            if ontology_id and is_gene_shaped_trait_ontology_id(ontology_id):
                errors.append(
                    f"analysis {analysis_id!r} has gene-shaped trait_ontology_id "
                    f"{ontology_id!r}; trait_ontology_id must be an ontology term "
                    "(or empty), never a gene or protein identifier"
                )
            elif not is_canonical_trait_ontology_id(ontology_id):
                errors.append(
                    f"analysis {analysis_id!r} has trait_ontology_id {ontology_id!r}, "
                    "which is not a CURIE or a list of CURIEs joined by "
                    f"{TRAIT_ONTOLOGY_ID_SEPARATOR!r}"
                )
            if is_authority_name_trait_ontology_label(row.get("trait_ontology_label") or ""):
                errors.append(
                    f"analysis {analysis_id!r} has trait_ontology_label "
                    f"{row.get('trait_ontology_label')!r}, which names an identifier "
                    "authority rather than a Trait; use the trait label or leave it "
                    "empty"
                )

    # Assigned Ancestry is the registry-normalised super-population code, never a
    # free-text Source Ancestry Label. Empty is the one valid way to record an
    # Analysis that is unassigned; "European" is not a synonym for "EUR".
    if "assigned_ancestry" in table.fieldnames:
        for row in table.rows:
            value = (row.get("assigned_ancestry") or "").strip()
            if value and value not in SUPERPOPULATIONS:
                analysis_id = row.get("analysis_id") or "<unknown analysis_id>"
                errors.append(
                    f"analysis {analysis_id!r} has assigned_ancestry {value!r}; "
                    f"expected one of {list(SUPERPOPULATIONS)} or empty for "
                    "unassigned"
                )

    # Case/control counts are required only for case-control semantics, and
    # absence is distinct from zero. Storing 0 for a non-case-control Analysis
    # fabricates an event count that the evidence does not support.
    if "sample_size_kind" in table.fieldnames:
        for row in table.rows:
            kind = (row.get("sample_size_kind") or "").strip()
            if not kind or kind == "case_control":
                continue
            analysis_id = row.get("analysis_id") or "<unknown analysis_id>"
            for column in ("n_cases", "n_controls"):
                if column not in table.fieldnames:
                    continue
                value = (row.get(column) or "").strip()
                if value:
                    errors.append(
                        f"analysis {analysis_id!r} has {column}={value!r} but "
                        f"sample_size_kind={kind!r} is not 'case_control'; "
                        "case and control counts must be absent when not applicable"
                    )

    active_table = table
    if "exclude_from_build" in table.fieldnames:
        active_table = opengwasdb_analyses.AnalysesTable(
            fieldnames=table.fieldnames,
            rows=tuple(
                row for row in table.rows
                if row.get("exclude_from_build") != "true"
            ),
        )

    try:
        analysis_errors = opengwasdb_analyses.validate_analyses(active_table)
    except Exception as exc:
        errors.append(f"failed to validate analyses.tsv: {type(exc).__name__}: {exc}")
        analysis_errors = []

    # Required values must be present in a bundle Store Release Build builds
    # (#247). One it will not build -- a candidate still being resolved, or a
    # retired release -- may leave them blank; what a candidate may leave blank
    # is Manifest Generation's policy, not this contract's (#250). Legacy trial
    # releases OGS-00001 and OGS-00002 are tolerated pending external study
    # metadata and upstream schema resolution (issue #134), strictly scoped to
    # those two so that any new release (including any future ragged-BESD
    # build) fails loudly if required Analysis values are blank.
    allow_blank_overlay_values = (
        not is_buildable(bundle)
        or bundle.store_id in LEGACY_BLANK_ANALYSIS_RELEASES
    )
    suppressed_blank_values = 0
    for error in analysis_errors:
        if allow_blank_overlay_values and "has no value for required column" in error:
            suppressed_blank_values += 1
            continue
        errors.append(error)
    # Surface the exemption on check()'s second channel instead of silently
    # discarding it: a clean error list must not erase 70 interpretation-bearing
    # values (issue #142). The suppressed strings are all one form, so the
    # disclosure is the count, not a 70-line echo.
    if suppressed_blank_values:
        tolerated.append(
            ToleratedGap(
                store_id=bundle.store_id,
                count=suppressed_blank_values,
                detail="blank required Analysis values",
                citation=(
                    "#134"
                    if bundle.store_id in LEGACY_BLANK_ANALYSIS_RELEASES
                    else "not buildable"
                ),
            )
        )

    if {"checksum", "checksum_algorithm"}.issubset(table.fieldnames):
        lengths = {"md5": 32, "sha1": 40, "sha256": 64}
        for row in table.rows:
            checksum = (row.get("checksum") or "").strip()
            algorithm = (row.get("checksum_algorithm") or "").strip()
            analysis_id = row.get("analysis_id") or "<unknown analysis_id>"
            if not checksum and not algorithm:
                continue
            if algorithm not in lengths:
                errors.append(
                    f"analysis {analysis_id!r} has unsupported "
                    f"checksum_algorithm {algorithm!r}"
                )
            elif not _is_valid_hex(checksum, lengths[algorithm]):
                errors.append(
                    f"analysis {analysis_id!r} has invalid {algorithm} "
                    f"checksum {checksum!r}"
                )
    return errors, tolerated


def _entry_kind(path: Path) -> str:
    """``absent``, ``file`` or ``directory``; ``other`` for a symbolic link or anything else.

    A bundle's contract files are real files in the bundle, never links out of it.
    """
    if path.is_symlink():
        return "other"
    if not path.exists():
        return "absent"
    if path.is_file():
        return "file"
    return "directory" if path.is_dir() else "other"


def _resolves_inside(root: Path, path: Path) -> bool:
    """Whether `path` resolves to a location inside `root`'s own resolved location.

    A bundle's carried files are its own bytes, so a `sidecars/` directory that
    is a symbolic link out of the bundle, or a file that resolves out of it
    through one, is not a carried file even when the final entry is a regular
    file (CONTRIBUTING, keep Release Bundles self-contained). Both sides are
    resolved, so a bundle reached through a link of its own -- the registry
    itself linked into place -- is still its own location.
    """
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:  # An unreadable ancestor is not provably inside the bundle.
        return False


def _carried_file(root: Path, relative: str, field: str = "sparse_regions") -> dict[str, Any]:
    """`Bundle`'s fields for the optional contract file ``root/relative`` (issue #459).

    One read at :func:`load`, so a planner or a guard can ask whether the bundle
    carries an optional contract file without touching the filesystem itself.
    Three answers, and absence is only one of them: the file is carried and
    named; the bundle has nothing there; or the bundle has something there that
    it does not carry -- a link out of it, a link out of it by an ancestor, a
    directory, a device (see :func:`_entry_kind`) -- which is a defect, reported
    rather than read as absence, so a bundle cannot lose its recorded regions
    silently (CONTRIBUTING, fail loudly rather than silently skipping).
    """
    path = record_files.stored(root / relative)
    kind = _entry_kind(path)
    found, defect = f"{field}_path", f"{field}_defect"
    if kind == "absent":
        return {found: None, defect: None}
    if kind == "file" and _resolves_inside(root, path):
        return {found: path, defect: None}
    if kind == "file":
        return {
            found: None,
            defect: (
                f"{relative} resolves outside the bundle, to {path.resolve()}; "
                "a bundle carries its own files, not one linked in from elsewhere"
            ),
        }
    return {found: None, defect: f"{relative} must be a regular file, not a {kind} entry"}


def _analyses_reader(bundle: Bundle) -> Callable[[], opengwasdb_analyses.AnalysesTable]:
    """``analyses.tsv``, parsed at most once by one ``check()``; a failed parse raises again."""

    @functools.cache
    def read() -> opengwasdb_analyses.AnalysesTable:
        from opengwasdb.model import analyses as opengwasdb_analyses

        return record_files.read_with(opengwasdb_analyses.read_analyses, bundle.analyses_path)

    return read


def read_sidecar_rows(path: Path) -> tuple[list[str], list[list[str]]]:
    """Header and rows of a strict TSV sidecar, or raise ``ValueError``.

    The one strict TSV reader of the contract; `ogstores.increment` reads an
    increment's tables through it too (ADR 0045).
    """
    with record_files.open_text(path) as fh:
        return _sidecar_rows(list(csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)))


def read_sidecar_text(text: str) -> tuple[list[str], list[list[str]]]:
    """`read_sidecar_rows` of a table held in memory, at the same physical records."""
    return _sidecar_rows(list(csv.reader(io.StringIO(text, newline=""), delimiter="\t", quoting=csv.QUOTE_NONE)))


def _sidecar_rows(rows: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    if not rows:
        raise ValueError("is empty; it needs at least a header")
    header, body = rows[0], rows[1:]
    for number, row in enumerate(body, 2):
        if len(row) != len(header):
            raise ValueError(f"line {number} has {len(row)} fields; the header has {len(header)}")
    return header, body


def _quality_check_column_errors(header: Sequence[str]) -> list[str]:
    leading = len(QUALITY_CHECK_LEADING_COLUMNS)
    expected = (
        f"columns must be {', '.join(QUALITY_CHECK_LEADING_COLUMNS)}, then one "
        f"<check>, <check>{QUALITY_CHECK_MEASURED_SUFFIX} pair per Quality Check"
    )
    pairs = header[leading:]
    if tuple(header[:leading]) != QUALITY_CHECK_LEADING_COLUMNS or not pairs or len(pairs) % 2:
        return [f"{QUALITY_CHECKS_SIDECAR}: {expected}; got {list(header)}"]
    names = pairs[0::2]
    for name, measured in zip(names, pairs[1::2]):
        if not name.isidentifier() or measured != f"{name}{QUALITY_CHECK_MEASURED_SUFFIX}":
            return [f"{QUALITY_CHECKS_SIDECAR}: {expected}; {name!r} is followed by {measured!r}"]
    if len(set(names)) != len(names):
        return [f"{QUALITY_CHECKS_SIDECAR}: columns name a Quality Check twice: {names}"]
    return []


def _exclusion_reasons(bundle: Bundle) -> dict[str, str] | None:
    """``analysis_id -> reason`` from ``sidecars/exclusions.tsv``, or ``None`` if absent."""
    path = record_files.stored(bundle.root / EXCLUSIONS_SIDECAR)
    if not path.is_file() or path.is_symlink():
        return None
    header, body = read_sidecar_rows(path)
    if "analysis_id" not in header or "reason" not in header:
        raise ValueError(f"{EXCLUSIONS_SIDECAR} needs analysis_id and reason columns")
    id_at, reason_at = header.index("analysis_id"), header.index("reason")
    return {row[id_at]: row[reason_at] for row in body}


def source_repairs_errors(
    where: str, header: Sequence[str], body: Sequence[Sequence[str]], checksums: Mapping[str, str], scope: str
) -> list[str]:
    """Why a ``source_repairs.tsv`` table does not describe the rows whose checksums are `checksums`.

    Exactly :data:`SOURCE_REPAIRS_COLUMNS`; one row per Analysis, each one of `scope` (the rows that
    table's checksums come from), naming a repair, and naming its row's ``checksum`` as the copy.
    """
    if tuple(header) != SOURCE_REPAIRS_COLUMNS:
        return [f"{where} has columns {list(header)}, not {list(SOURCE_REPAIRS_COLUMNS)}"]
    errors: list[str] = []
    seen: set[str] = set()
    for cells in body:
        record = dict(zip(header, cells))
        analysis_id = record["analysis_id"]
        if analysis_id in seen:
            errors.append(f"{where}: {analysis_id!r} is named twice")
        seen.add(analysis_id)
        if analysis_id not in checksums:
            errors.append(f"{where}: {analysis_id!r} is not {scope}")
        elif record["sha256"] != checksums[analysis_id]:
            errors.append(f"{where}: {analysis_id!r} names the copy {record['sha256']!r}, not its row's checksum "
                          f"{checksums[analysis_id]!r}")
        if not record["repair"].strip() or not record["original_sha256"].strip():
            errors.append(f"{where}: {analysis_id!r} names no repair or no original checksum")
        if record["parameters"]:
            try:
                parse_repair_parameters(record["parameters"])
            except ValueError as exc:
                errors.append(f"{where}: {analysis_id!r}: {exc}")
        elif record["repair"] in COUNTED_REPAIRS:
            errors.append(f"{where}: {analysis_id!r} is a {record['repair']} copy that records no parameters")
    return errors


def _check_source_repairs(bundle: Bundle) -> list[str]:
    """Validate ``sidecars/source_repairs.tsv`` against ``analyses.tsv`` when the bundle carries one (#643)."""
    path = record_files.stored(bundle.root / SOURCE_REPAIRS_SIDECAR)
    if not path.is_file():
        return []
    header, body = read_sidecar_rows(path)
    rows_header, rows = read_sidecar_rows(bundle.analyses_path)
    if "analysis_id" not in rows_header or "checksum" not in rows_header:
        return [f"{SOURCE_REPAIRS_SIDECAR}: analyses.tsv has no analysis_id and checksum to hold it to"]
    id_at, checksum_at = rows_header.index("analysis_id"), rows_header.index("checksum")
    checksums = {r[id_at]: r[checksum_at] for r in rows}
    return source_repairs_errors(SOURCE_REPAIRS_SIDECAR, header, body, checksums, "an analyses.tsv row")


def _check_source_lifts(bundle: Bundle) -> list[str]:
    """Validate ``sidecars/source_lifts.tsv`` against ``analyses.tsv`` when the bundle carries one (§3)."""
    path = record_files.stored(bundle.root / SOURCE_LIFTS_SIDECAR)
    if not path.is_file():
        return []
    header, body = read_sidecar_rows(path)
    rows_header, rows = read_sidecar_rows(bundle.analyses_path)
    id_at, checksum_at = rows_header.index("analysis_id"), rows_header.index("checksum")
    return source_lifts_errors(SOURCE_LIFTS_SIDECAR, header, body,
                               {r[id_at]: r[checksum_at] for r in rows}, "an analyses.tsv row")


def _check_quality_checks(
    bundle: Bundle, analyses: Callable[[], opengwasdb_analyses.AnalysesTable]
) -> list[str]:
    """Validate ``sidecars/quality_checks.tsv`` when the bundle carries one (#285).

    It must name every ``analyses.tsv`` Analysis once, in the same order; use
    the controlled result vocabulary; and agree with ``analyses.tsv`` on which
    Analyses are excluded, and with ``sidecars/exclusions.tsv`` (when present)
    on why. Absent is valid.
    """
    path = record_files.stored(bundle.root / QUALITY_CHECKS_SIDECAR)
    kind = _entry_kind(path)
    if kind == "absent":
        return []
    if kind != "file":
        return [f"{QUALITY_CHECKS_SIDECAR} must be a regular file"]
    try:
        header, body = read_sidecar_rows(path)
    except (OSError, UnicodeDecodeError, ValueError, csv.Error) as exc:
        return [f"{QUALITY_CHECKS_SIDECAR} {exc}"]
    errors = _quality_check_column_errors(header)
    if errors:
        return errors

    table = analyses()
    expected: list[tuple[str, bool]] = []
    for index, row in enumerate(table.rows):
        analysis_id = (row.get("analysis_id") or "").strip()
        expected.append(
            (analysis_id, classify_exclusion(row.get(EXCLUDE_COLUMN), index, analysis_id))
        )
    found = [row[0] for row in body]
    wanted = [analysis_id for analysis_id, _ in expected]
    if found != wanted:
        missing = [aid for aid in wanted if aid not in set(found)]
        extra = [aid for aid in found if aid not in set(wanted)]
        detail = []
        if missing:
            detail.append(f"missing {missing[:5]}")
        if extra:
            detail.append(f"not in analyses.tsv {extra[:5]}")
        if not missing and not extra:
            detail.append("rows are not in analyses.tsv order")
        return [
            f"{QUALITY_CHECKS_SIDECAR} must have one row per analyses.tsv Analysis, "
            f"in its order: {'; '.join(detail)}"
        ]
    try:
        reasons = _exclusion_reasons(bundle)
    except (OSError, UnicodeDecodeError, ValueError, csv.Error) as exc:
        return [f"{EXCLUSIONS_SIDECAR} {exc}"]

    leading = len(QUALITY_CHECK_LEADING_COLUMNS)
    checks = list(zip(header[leading::2], range(leading, len(header), 2)))
    row_errors: list[str] = []
    for row, (analysis_id, excluded) in zip(body, expected):
        flag, reason = row[1], row[2]
        if flag not in ("", "true"):
            row_errors.append(f"{analysis_id}: exclude_from_build {flag!r} is not 'true' or empty")
        elif (flag == "true") != excluded:
            row_errors.append(
                f"{analysis_id}: exclude_from_build {flag!r} disagrees with analyses.tsv"
            )
        if excluded and not reason:
            row_errors.append(f"{analysis_id}: excluded with an empty exclusion_reason")
        if not excluded and reason:
            row_errors.append(f"{analysis_id}: included but has exclusion_reason {reason!r}")
        if excluded and reasons is not None and reasons.get(analysis_id) != reason:
            row_errors.append(
                f"{analysis_id}: exclusion_reason {reason!r} disagrees with "
                f"{EXCLUSIONS_SIDECAR} ({reasons.get(analysis_id)!r})"
            )
        for name, at in checks:
            if row[at] not in QUALITY_CHECK_RESULTS:
                row_errors.append(
                    f"{analysis_id}: {name} result {row[at]!r} is not one of "
                    f"{', '.join(QUALITY_CHECK_RESULTS)}"
                )
    shown = [f"{QUALITY_CHECKS_SIDECAR}: {error}" for error in row_errors[:_MAX_SIDECAR_ROW_ERRORS]]
    if len(row_errors) > _MAX_SIDECAR_ROW_ERRORS:
        shown.append(
            f"{QUALITY_CHECKS_SIDECAR}: {len(row_errors) - _MAX_SIDECAR_ROW_ERRORS} more row error(s)"
        )
    return shown


@dataclass(frozen=True)
class ColumnMapBinding:
    """The Build Recipe's ``column_map``: which map a mapped bundle reads through.

    ``name`` and ``sha256`` are the fingerprint OpenGWASDB records in a mapped
    Resolution Record (``resolution_config.column_map``) and Store manifest
    (``provenance.column_map``): the map's own ``name``, which may be any
    non-empty string, and the sha256 of its file's bytes. ``file`` is where the
    bundle carries it, under ``column_maps/``; a built-in map has none.
    """

    name: str
    sha256: str
    file: str | None = None

    @property
    def path(self) -> str | None:
        """The carried map, relative to the bundle root; ``None`` for a built-in."""
        return column_map_path(self.file) if self.file is not None else None

    def fingerprint(self) -> dict[str, str]:
        """The ``{name, sha256}`` a Resolution Record made with this map carries."""
        return {"name": self.name, "sha256": self.sha256}


def column_map_path(file: str) -> str:
    """Where a bundle carries a Column Map ``file``, relative to its root."""
    return f"{COLUMN_MAPS_DIR}/{file}"


def is_valid_column_map_file(file: object) -> bool:
    """A carried map's file name: the Indexed Variant Subset grammar, ending ``.toml``."""
    return (
        isinstance(file, str)
        and file.endswith(COLUMN_MAP_SUFFIX)
        and is_valid_indexed_subset_name(file)
    )


def _recipe_options(build: Mapping[str, Any]) -> Iterable[tuple[str, Mapping[Any, Any]]]:
    """``(block name, options)`` for each Store-producing Build Recipe block."""
    for block_name in sorted(STORE_PRODUCING_STEPS):
        block = build.get(block_name)
        options = block.get("options") if isinstance(block, Mapping) else None
        if isinstance(options, Mapping):
            yield block_name, options


def _variant_reference_options(build: Mapping[str, Any]) -> Iterable[tuple[str, Mapping[Any, Any]]]:
    """``(location, options)`` for each ``variant_reference`` pre-stage's own ``options``."""
    for block_name in sorted(STORE_PRODUCING_STEPS):
        block = build.get(block_name)
        if not isinstance(block, Mapping):
            continue
        for key in _VARIANT_REFERENCE_BLOCKS:
            declaration = block.get(key)
            options = declaration.get("options") if isinstance(declaration, Mapping) else None
            if isinstance(options, Mapping):
                yield f"{block_name}.{key}", options


def _column_map_option_errors(build: Mapping[str, Any]) -> list[str]:
    """``--column-map`` comes from the checksummed binding, never through ``options``."""
    errors: list[str] = []
    declared = [(f"{name}.options", options) for name, options in _recipe_options(build)]
    for where, options in [*declared, *((f"{w}.options", o) for w, o in _variant_reference_options(build))]:
        reserved = reserved_options(options, _COLUMN_MAP_OPTIONS)
        if reserved:
            errors.append(
                f"build.yaml {where} must not set {reserved}; the Column Map "
                f"is the Build Recipe's checksummed {COLUMN_MAP_KEY!r} binding"
            )
    return errors


def column_map_binding(build: Mapping[str, Any]) -> ColumnMapBinding | None:
    """The Build Recipe's Column Map binding, or ``None`` when it binds none.

    Only the recorded fields are read, with no file I/O, so the planner may
    call it (ADR 0031). Raises ``ValueError`` for a binding malformed in shape;
    that a built-in's checksum is the pinned package's is ``check()``'s and
    the run-time verification's to say.
    """
    binding, errors = _column_map_binding(build, check_builtin=False)
    if errors:
        raise ValueError("; ".join(errors))
    return binding


def _column_map_binding(
    build: Mapping[str, Any], *, check_builtin: bool = True
) -> tuple[ColumnMapBinding | None, list[str]]:
    """The Build Recipe's binding, or ``None`` when it binds none or binds one malformed.

    ``check_builtin`` compares a built-in's name and checksum with the pinned
    package, which reads the packaged map: only ``check()`` does.
    """
    if COLUMN_MAP_KEY not in build:
        return None, []
    raw = build[COLUMN_MAP_KEY]
    where = f"build.yaml {COLUMN_MAP_KEY}"
    shape = "a Column Map binding {name, sha256, file}, with no file for a built-in map"
    if raw is None:
        return None, [f"{where} must be {shape}, not null; omit the key to bind none"]
    if not isinstance(raw, Mapping):
        return None, [f"{where} must be {shape}, not {type(raw).__name__}"]
    errors: list[str] = []
    unknown = sorted(str(key) for key in raw if key not in COLUMN_MAP_BINDING_KEYS)
    if unknown:
        errors.append(f"{where} has unknown key(s) {unknown}; allowed are {list(COLUMN_MAP_BINDING_KEYS)}")
    name, sha256, file = raw.get("name"), raw.get("sha256"), raw.get("file")
    if not isinstance(name, str) or not name.strip():
        errors.append(f"{where} name must be a non-empty string, the map's own name; got {name!r}")
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
        errors.append(
            f"{where} sha256 must be the map file's sha256 as 64 lower-case hex "
            f"characters; got {sha256!r}"
        )
    if file is not None and not is_valid_column_map_file(file):
        errors.append(
            f"{where} file {file!r} must be a file name in {COLUMN_MAPS_DIR}/ matching "
            f"{INDEXED_SUBSET_NAME_RE.pattern}, with no '..', ending {COLUMN_MAP_SUFFIX}"
        )
    if file is None and isinstance(name, str) and check_builtin:
        builtins = _builtin_column_maps()
        packaged = builtins.get(name)
        if packaged is None:
            errors.append(
                f"{where} {name!r} names no built-in map and carries no file; a carried "
                f"map needs file, and the built-ins are {sorted(builtins)}"
            )
        elif isinstance(sha256, str) and _SHA256_RE.fullmatch(sha256) and sha256 != packaged:
            errors.append(
                f"{where} sha256 {sha256} is not built-in Column Map {name!r}'s: the "
                f"pinned opengwasdb ships it with sha256 {packaged}"
            )
    if errors:
        return None, errors
    return ColumnMapBinding(name=name, sha256=sha256, file=file), []


@functools.cache
def _builtin_column_maps() -> dict[str, str]:
    """OpenGWASDB's built-in Column Maps by name, each with the sha256 of the file it ships.

    Imported when a binding names a built-in, not with this module: importing
    the package takes over a second, and every Snakemake job imports this one.
    """
    from opengwasdb.readers.column_map import BUILTIN_COLUMN_MAPS, load_column_map

    return {name: load_column_map(name).sha256 for name in BUILTIN_COLUMN_MAPS}


def _column_map_reference_errors(
    build: Mapping[str, Any],
    rows: Sequence[Mapping[str, str]],
    binding_declared: bool,
) -> list[str]:
    """A bundle binds a map exactly when one of its Analyses reads through it.

    A row reads through its own ``source_reader_capability``, or, left blank,
    through the Build Recipe's ``source-reader-capability``.
    """
    inherited = {
        str(value).strip()
        for _, options in _recipe_options(build)
        for key, value in options.items()
        if normalize_option_key(key) == _READER_OPTION
    }
    own = [(row.get("source_reader_capability") or "").strip() for row in rows]
    named = sum(capability == COLUMN_MAP_CAPABILITY for capability in own)
    inheriting = sum(not capability for capability in own) if COLUMN_MAP_CAPABILITY in inherited else 0
    if named + inheriting and not binding_declared:
        return [
            f"Column Map missing: {named + inheriting} analyses.tsv row(s) read through "
            f"{COLUMN_MAP_CAPABILITY} ({named} named, {inheriting} from the Build Recipe), "
            f"but build.yaml binds no {COLUMN_MAP_KEY!r}"
        ]
    if binding_declared and not named + inheriting:
        return [
            f"Column Map bound in build.yaml, but no Analysis reads through it: no "
            f"analyses.tsv row names {COLUMN_MAP_CAPABILITY} or inherits it from the "
            "Build Recipe"
        ]
    return []


def _column_map_file_errors(path: Path, relative: str, binding: ColumnMapBinding) -> list[str]:
    """Checksum and shallow shape of a carried map; OpenGWASDB validates the rest."""
    data = path.read_bytes()
    errors: list[str] = []
    digest = hashlib.sha256(data).hexdigest()
    if digest != binding.sha256:
        errors.append(
            f"Column Map {relative} has sha256 {digest}; build.yaml "
            f"{COLUMN_MAP_KEY}.sha256 records {binding.sha256}"
        )
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return [*errors, f"Column Map {relative} is not UTF-8 TOML: {exc}"]
    for key in ("column_map_version", "name"):
        if key not in document:
            errors.append(f"Column Map {relative} is missing {key!r}")
    if "name" in document and document["name"] != binding.name:
        errors.append(
            f"Column Map {relative} names itself {document['name']!r}; build.yaml "
            f"binds {binding.name!r}"
        )
    return errors


def _bound_column_map_file(build: Mapping[str, Any]) -> tuple[bool, str | None]:
    """``(known, path)``: the carried map the Build Recipe binds, if it can be told.

    Read from the binding's ``file`` alone, so a defect in its other fields
    does not hide one in ``column_maps/``. A binding that is not a mapping, or
    whose ``file`` is malformed, binds no file anyone can name: ``known`` is
    then false. No binding, or a built-in one, binds no file.
    """
    raw = build.get(COLUMN_MAP_KEY)
    if COLUMN_MAP_KEY in build and not isinstance(raw, Mapping):
        return raw is None, None
    file = raw.get("file") if isinstance(raw, Mapping) else None
    if file is None:
        return True, None
    return (True, column_map_path(file)) if is_valid_column_map_file(file) else (False, None)


def _carried_column_map_errors(
    bundle: Bundle, build: Mapping[str, Any], binding: ColumnMapBinding | None
) -> list[str]:
    """``column_maps/`` holds the bound map, checksummed, and nothing else."""
    directory = Path(bundle.root) / COLUMN_MAPS_DIR
    kind = _entry_kind(directory)
    if kind not in ("absent", "directory"):
        return [f"Column Map directory {COLUMN_MAPS_DIR}/ must be a directory, not a symbolic link or file"]
    known, expected = _bound_column_map_file(build)
    errors: list[str] = []
    if kind == "directory" and known:
        bound = expected or (f"built-in {binding.name!r}" if binding is not None else "no carried map")
        for entry in sorted(directory.iterdir()):
            relative = column_map_path(entry.name)
            if relative != expected:
                errors.append(f"Column Map {relative} is carried but not bound: build.yaml binds {bound}")
    if expected is None:
        return errors
    path = Path(bundle.root) / expected
    match _entry_kind(path):
        case "absent":
            errors.append(f"Column Map: build.yaml binds {expected}, but the bundle does not carry it")
        case "file" if binding is not None:
            errors.extend(_column_map_file_errors(path, expected, binding))
        case "file":
            pass  # The binding's own errors say why its checksum cannot be compared.
        case _:
            errors.append(f"Column Map {expected} must be a regular file")
    return errors


def _check_column_map(
    bundle: Bundle, analyses: Callable[[], opengwasdb_analyses.AnalysesTable]
) -> tuple[list[str], list[ToleratedGap]]:
    """A mapped bundle binds its Column Map and carries it, checksummed (#292, ADR 0036).

    The map is checked shallowly: readable TOML with ``column_map_version`` and
    a ``name`` equal to the binding's. Its full validation is OpenGWASDB's, at
    resolution and build. A built-in's sha256 is checked against the map file
    the pinned package ships.
    """
    build = bundle.build if isinstance(bundle.build, Mapping) else {}
    binding_declared = COLUMN_MAP_KEY in build
    binding, errors = _column_map_binding(build)
    errors += _column_map_option_errors(build)
    rows = None
    if _entry_kind(Path(bundle.analyses_path)) == "file":
        try:
            rows = analyses().rows
        except Exception:  # The analyses.tsv stage reports why it cannot be read.
            pass
    if rows is not None:
        errors += _column_map_reference_errors(build, rows, binding_declared)
    errors += _carried_column_map_errors(bundle, build, binding)
    return errors, []


def _check_sparse_regions(bundle: Bundle) -> list[str]:
    """A bundle's recorded regions are a regular file inside it, where it has one (#459).

    Absence is valid: a bundle that records no regions builds without
    ``--regions``, exactly as every bundle did before #459. Anything else at
    that path is reported by name, so `bundle-check` fails rather than the
    bundle quietly building a Store with no regions to record.
    """
    return [bundle.sparse_regions_defect] if bundle.sparse_regions_defect else []


def render_not_imputed(named: Mapping[str, str]) -> bytes:
    """``sidecars/not_imputed.json``'s bytes for ``named``: one canonical rendering (#618).

    Keys sorted, so the same declaration always gives the same bytes and the
    same binding; the engine records the names in ``analysis_index`` order
    whatever order the file gives them.
    """
    return (json.dumps(dict(sorted(named.items())), indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def not_imputed_binding(build: Mapping[str, Any]) -> str | None:
    """The sha256 the Build Recipe binds ``sidecars/not_imputed.json`` to, or ``None`` (#618).

    Reads the recorded field only, so the planner may call it. A binding that is
    not exactly ``{sha256: <64 lower-case hex>}`` raises ``ValueError``.
    """
    if NOT_IMPUTED_KEY not in build:
        return None
    raw = build[NOT_IMPUTED_KEY]
    if not (isinstance(raw, Mapping) and set(raw) == {"sha256"}
            and isinstance(raw["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", raw["sha256"])):
        raise ValueError(
            f"build.yaml {NOT_IMPUTED_KEY} must be {{sha256: <64 lower-case hex>}}, the checksum of "
            f"{NOT_IMPUTED_SIDECAR}, not {raw!r}"
        )
    return raw["sha256"]


def not_imputed_agreement(bundle: Bundle) -> str | None:
    """Why the bundle's carried table and its binding disagree in presence, or ``None`` (#618).

    No file is read: a binding with no carried file, a carried file with no
    binding, or an entry that is not a carried file. The bytes are compared
    with the binding where they are read (:func:`check`, the staging).
    """
    if bundle.not_imputed_defect:
        return bundle.not_imputed_defect
    try:
        bound = not_imputed_binding(bundle.build if isinstance(bundle.build, Mapping) else {})
    except ValueError as exc:
        return str(exc)
    if bound is not None and bundle.not_imputed_path is None:
        return f"build.yaml binds {NOT_IMPUTED_SIDECAR} ({NOT_IMPUTED_KEY}), which the bundle does not carry"
    if bound is None and bundle.not_imputed_path is not None:
        return (
            f"the bundle carries {NOT_IMPUTED_SIDECAR}, which build.yaml does not bind ({NOT_IMPUTED_KEY}); "
            "regenerate the bundle so the Build Recipe names the table it was made with"
        )
    return None


def not_imputed_unbuilt(named: Iterable[str], rows: Iterable[Mapping[str, str]]) -> list[str]:
    """The named Analyses that are not built from ``rows`` (``analyses.tsv``), in order (#618).

    A completion holds only what the build built, so a name for an Analysis that
    is excluded from the build, or not in the release at all, records a reason
    for nothing; the engine would refuse it.
    """
    built = {
        row.get("analysis_id", ""): None
        for index, row in enumerate(rows, 1)
        if not classify_exclusion(row.get("exclude_from_build"), index, row.get("analysis_id", ""))
    }
    return sorted(set(named) - set(built))


def declares_not_imputed(bundle: Bundle) -> bool:
    """Whether the bundle declares a not-imputed table: it carries ``sidecars/not_imputed.json`` or binds one (#618).

    The declaration, not a path, says whether ``work/not_imputed.json`` in a
    plan is the staged carried table: a bundle that declares none may still name
    a file there through ``complete.options.not-imputed``, its own input, which
    nothing stages over, strips or holds to a binding. One without the other is
    a disagreement :func:`not_imputed_agreement` names.
    """
    return bundle.not_imputed_path is not None or bundle.build.get(NOT_IMPUTED_KEY) is not None


def read_not_imputed_table(path: Path | str) -> dict[str, str]:
    """The ``{analysis_id: reason}`` JSON object at ``path``, the engine's ``--not-imputed`` file contract (#618).

    The file is the engine command line's input, so it is read here by its
    documented format, not by importing the engine's reader
    (docs/architecture/engine-imports-baseline.yaml only shrinks):
    ``complete-hybrid`` reads it again when it runs. Refused, by ``ValueError``
    naming why: unreadable or malformed JSON, anything but a non-empty object,
    a key named more than once, and a blank or non-text id or reason.
    """
    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _value in pairs]
        twice = sorted({key for key in keys if keys.count(key) > 1})
        if twice:
            raise ValueError(f"names {', '.join(map(repr, twice))} more than once: each Analysis is left "
                             "uncompleted once, for one reason")
        return dict(pairs)

    try:
        named = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=once)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(named, dict) or not named:
        raise ValueError(f"{path}: not a JSON object of analysis_id to reason, or empty")
    unreasoned = sorted(
        str(aid) for aid, reason in named.items()
        if not aid.strip() or not isinstance(reason, str) or not reason.strip()
    )
    if unreasoned:
        raise ValueError(f"{path}: {', '.join(map(repr, unreasoned))} named with no reason; each Analysis "
                         "left uncompleted records why")
    return dict(named)


def bound_not_imputed(bundle: Bundle) -> dict[str, str] | None:
    """The ``{analysis_id: reason}`` the bundle's bound table names, or ``None`` when it carries none (#618).

    Raises ``ValueError`` naming why unless the table and its binding agree,
    its bytes are the ones build.yaml binds, and they are the engine's
    ``--not-imputed`` contract. Whether each name is built is
    :func:`check`'s to say.
    """
    disagreement = not_imputed_agreement(bundle)
    if disagreement:
        raise ValueError(disagreement)
    if bundle.not_imputed_path is None:
        return None
    path = bundle.not_imputed_path
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    bound = not_imputed_binding(bundle.build)
    if actual != bound:
        raise ValueError(f"{NOT_IMPUTED_SIDECAR} has sha256 {actual}, but build.yaml binds {bound}")
    try:
        return read_not_imputed_table(path)
    except ValueError as exc:
        raise ValueError(f"{NOT_IMPUTED_SIDECAR}: {exc}") from exc


def _check_not_imputed(bundle: Bundle) -> list[str]:
    """``sidecars/not_imputed.json`` is bound, unchanged, the engine's contract, and names built Analyses (#618).

    Absent and unbound is valid: a completion then leaves no Analysis
    Observed-Only by name, as before #618.
    """
    try:
        named = bound_not_imputed(bundle)
    except ValueError as exc:
        return [str(exc)]
    if named is None:
        return []
    with record_files.open_text(bundle.analyses_path) as handle:
        unbuilt = not_imputed_unbuilt(named, csv.DictReader(handle, delimiter="\t"))
    if unbuilt:
        return [
            f"{NOT_IMPUTED_SIDECAR} names {', '.join(unbuilt)}, which this release does not build: a "
            "completion holds only built Analyses"
        ]
    return []


def _check_increments(bundle: Bundle, registry_root: Path | str | None) -> list[str]:
    """The Increment Bundles under ``increments/`` (ADR 0045); imported here, as it imports this module."""
    from ogstores import increment

    return increment.check(bundle, registry_root)


def _check_increment_transitions(bundle: Bundle, previous: str | Bundle | None) -> list[str]:
    """Each increment's status moved legally from the previous bundle's (ADR 0045 §4); only with a previous bundle."""
    if not isinstance(previous, Bundle):
        return []
    from ogstores import increment

    return increment.transition_errors(previous, bundle)


def check(
    bundle: Bundle,
    previous_status: str | Bundle | None = None,
    registry_root: Path | str | None = None,
) -> CheckResult:
    """Return every registry-side error found in ``bundle``; never raise.

    The primary return channel is the errors list itself (empty means valid),
    kept a plain ``list`` by making :class:`CheckResult` a ``list`` subclass, so
    every existing caller comparing ``== []``, iterating, or testing membership
    is unchanged. The second channel is ``CheckResult.tolerated``: the
    suppressions the #134 legacy exemption (and a bundle that is not buildable)
    deliberately tolerate, each with its count and citation, so a caller can
    surface the gap instead of a clean ``[]`` silently erasing it (issue #142).

    The check reads files contained in the Release Bundle and other registered
    bundles needed to resolve lineage. It never resolves source paths, uses an
    artifact-root helper, or opens/inspects a built Store.
    """
    errors: list[str] = []
    tolerated: list[ToleratedGap] = []
    analyses = _analyses_reader(bundle)
    stages: tuple[
        tuple[str, Callable[[], tuple[list[str], list[ToleratedGap]]]], ...
    ] = (
        ("bundle identity", lambda: (_check_identity(bundle), [])),
        ("release.yaml", lambda: (_check_release(bundle), [])),
        (SHARED_HYBRID_KEY, lambda: (_check_shared_hybrid(bundle), [])),
        ("build.yaml", lambda: (_check_build(bundle), [])),
        ("Release Status transition", lambda: (_check_previous_status(bundle, previous_status), [])),
        ("Release Lineage", lambda: (_check_lineage(bundle, registry_root), [])),
        ("validation.yaml", lambda: (_check_validation(bundle), [])),
        ("record files", lambda: (_check_record_files(bundle), [])),
        ("analyses.tsv", lambda: _check_analyses(bundle, analyses)),
        (QUALITY_CHECKS_SIDECAR, lambda: (_check_quality_checks(bundle, analyses), [])),
        (SPARSE_REGIONS_SIDECAR, lambda: (_check_sparse_regions(bundle), [])),
        (NOT_IMPUTED_SIDECAR, lambda: (_check_not_imputed(bundle), [])),
        (SOURCE_REPAIRS_SIDECAR, lambda: (_check_source_repairs(bundle), [])),
        (SOURCE_LIFTS_SIDECAR, lambda: (_check_source_lifts(bundle), [])),
        ("Column Map", lambda: _check_column_map(bundle, analyses)),
        ("increments", lambda: (_check_increments(bundle, registry_root), [])),
        ("increment transitions", lambda: (_check_increment_transitions(bundle, previous_status), [])),
    )
    for label, stage in stages:
        try:
            stage_errors, stage_tolerated = stage()
        except Exception as exc:  # The public contract is diagnostic, never exceptional.
            errors.append(f"{label} could not be checked: {type(exc).__name__}: {exc}")
            continue
        errors.extend(stage_errors)
        tolerated.extend(stage_tolerated)
    return CheckResult(errors, tolerated)


__all__ = [
    "COMPLETED_RELEASE_SUFFIX",
    "record_release_ids",
    "registered_release_id",
    "ASSOCIATION_COVERAGES",
    "read_sidecar_rows",
    "BUILDABLE_STATUSES",
    "BUILD_REQUIRED_KEYS",
    "COLUMN_MAPS_DIR",
    "COLUMN_MAP_BINDING_KEYS",
    "COLUMN_MAP_CAPABILITY",
    "COLUMN_MAP_KEY",
    "COLUMN_MAP_SUFFIX",
    "DENSE_COMPONENT_ONLY_GWAS_COVERAGE",
    "Bundle",
    "CheckResult",
    "ColumnMapBinding",
    "column_map_binding",
    "LEGACY_ANALYSIS_ID_RELEASES",
    "LEGACY_BLANK_ANALYSIS_RELEASES",
    "LEGAL_STATUS_TRANSITIONS",
    "PUBLISHED_COMPLETION_STATES",
    "QUALITY_CHECKS_SIDECAR",
    "QUALITY_CHECK_LEADING_COLUMNS",
    "QUALITY_CHECK_MEASURED_SUFFIX",
    "QUALITY_CHECK_RESULTS",
    "NotBuildableError",
    "RELEASE_REQUIRED_KEYS",
    "SHARED_HYBRID_KEY",
    "shared_hybrid_ancestry",
    "SPARSE_REGIONS_SIDECAR",
    "SOURCE_REPAIRS_COLUMNS",
    "COUNTED_REPAIRS",
    "REPAIR_PARAMETERS",
    "parse_repair_parameters",
    "repair_parameters_differences",
    "repair_parameters_text",
    "SOURCE_REPAIRS_SIDECAR",
    "SOURCE_LIFTS_COLUMNS",
    "SOURCE_LIFTS_SIDECAR",
    "LIFT_KEYS",
    "LIFT_PANEL_KEY",
    "lift_errors",
    "lift_row",
    "source_lifts_errors",
    "source_repairs_errors",
    "NOT_IMPUTED_SIDECAR",
    "NOT_IMPUTED_KEY",
    "render_not_imputed",
    "not_imputed_binding",
    "not_imputed_agreement",
    "bound_not_imputed",
    "declares_not_imputed",
    "read_not_imputed_table",
    "not_imputed_unbuilt",
    "STORE_PRODUCING_STEPS",
    "SUPERPOPULATIONS",
    "TRAIT_ONTOLOGY_ID_SEPARATOR",
    "ToleratedGap",
    "VALIDATED_RECORD_STATUSES",
    "CANDIDATE_OBSERVED",
    "STORE_VALIDATOR_NAME",
    "is_candidate_record",
    "VALID_STATUSES",
    "build_refusal",
    "check",
    "column_map_path",
    "declared_reference_pins",
    "is_authority_name_trait_ontology_label",
    "is_buildable",
    "is_canonical_trait_ontology_id",
    "is_completion_pending",
    "is_gene_shaped_trait_ontology_id",
    "is_legal_status_transition",
    "is_trait_ontology_curie",
    "is_valid_column_map_file",
    "load",
    "manifest_summary",
    "membership_ids",
    "observed_flag",
    "partition_buildable",
    "published_completion_state",
    "partition_membership",
    "refuse_unbuildable",
    "reserved_options",
    "summarise",
    "top_hit_counts_text",
    "trait_ontology_id_terms",
    "unrenderable_options",
    "validate_status_transition",
]
