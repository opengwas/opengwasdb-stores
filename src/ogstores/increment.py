"""Increment Bundles: Analyses join and leave a published Store under its Store id (ADR 0045).

An increment is declared in its own directory inside the Release Bundle,
``stores/<id>/increments/<nnnn>/``. It holds ``increment.yaml`` (the
declaration, the owner's acceptance and, once published, the lineage), the
rows it adds in the bundle's columns (``analyses.tsv``), their per-Analysis
sidecars, and ``source-record.json``, the owner-attested facts the published
release did not record. It touches no other bundle file until the increment
route publishes it (#560) and folds it in.

This module owns:

- the contract (`check`), which `bundle.check` applies to every increment;
- the acceptance digest (`content_sha256`), which binds the owner's acceptance
  to the increment's bytes;
- the fold (`fold`), the pure function the route applies at publication: the
  increment's rows appended to ``analyses.tsv`` and each per-Analysis sidecar,
  and each declared drop's exclusion columns set;
- the increment's own status lifecycle (`validate_transition`).

It never opens a Store (ADR 0023).
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date as _date
from pathlib import Path
from typing import Any

import yaml

from ogstores import bundle as bundle_module
from ogstores import licences, manifest, record_files, resources
from ogstores.bundle import Bundle

INCREMENTS_DIRNAME: str = "increments"
INCREMENT_FILE: str = "increment.yaml"
SOURCE_RECORD_FILE: str = "source-record.json"
ANALYSES_FILE: str = "analyses.tsv"
SIDECARS_DIRNAME: str = "sidecars"
#: The declaration of a same-ID correction (ADR 0045, 17 December amendment). Its presence alone,
#: whatever its value, refuses the contract and the fold: only `ogstores.correction` reads it, and
#: folds it in memory; no route applies one yet (#626).
CORRECTIONS_KEY: str = "corrections"
#: Published Analyses the increment rebuilds from a repaired source, under their own ids (ADR 0046 §11).
#: Each entry is ``{fault, issue, repaired, analysis_ids[, filter_evidence, moved_filters]}``: one fault,
#: many ids.
REPLACEMENTS_KEY: str = "replacements"
#: Excluded audit rows the increment admits, under their own ids (ADR 0046 §8).
#: Each entry is ``{changed, evidence, analysis_ids[, never_admitted]}``.
READMISSIONS_KEY: str = "readmissions"
#: The fields each entry of a declaration needs beside `analysis_ids`, and the ones it may add.
DECLARED_FIELDS: dict[str, tuple[str, ...]] = {
    REPLACEMENTS_KEY: ("fault", "issue", "repaired"), READMISSIONS_KEY: ("changed", "evidence"),
}
#: A replacement's reviewed floors, ``{filter column: new floor}`` (`REPLACEMENT_FILTER_COLUMNS`).
MOVED_FILTERS_KEY: str = "moved_filters"
#: Optional text: a replacement's `filter_evidence` says why whether its MAF or INFO filter applies
#: changed; a re-admission's `never_admitted` says why release.yaml's mention of it is no removal.
OPTIONAL_DECLARED_FIELDS: dict[str, tuple[str, ...]] = {
    REPLACEMENTS_KEY: ("filter_evidence", "moved_filters"), READMISSIONS_KEY: ("never_admitted",),
}
#: The declared fields that hold a list of names rather than text: a replacement's `repaired`,
#: the build inputs its repair changed (`REPLACEMENT_BUILD_INPUTS`).
LIST_DECLARED_FIELDS: frozenset[str] = frozenset({"repaired"})
#: Where an increment keeps the bundle's rows its replacements and re-admissions supersede:
#: ``superseded/analyses.tsv`` and ``superseded/sidecars/*.tsv``, byte for byte as the bundle held
#: them when the increment was emitted (ADR 0046 §11). They are never folded.
SUPERSEDED_DIRNAME: str = "superseded"
#: The columns a replacement keeps, by what they describe: a change to any is a new Analysis with
#: its own id (ADR 0046 §11, #643).
REPLACEMENT_KEPT_COLUMNS: dict[str, tuple[str, ...]] = {
    "identity": ("analysis_id", "source_analysis_id"),
    "trait": ("source_label", "analysis_label", "trait_ontology_label", "trait_ontology_id",
              "trait_ontology_mapping_method"),
    "publication": ("publication_doi", "publication_pmid", "consortium", "first_author"),
    "sample": ("source_ancestry_label", "sample_size_scope", "analysis_group_id"),
}
#: The build inputs a repair changes, by what they are. A replacement changes at least one, names
#: each it changes in `repaired`, and changes each it names: an unchanged source under an
#: unchanged scale and count would publish the same Analysis as a repair (#643). The counts are
#: case-count semantics only: `sample_size_kind` becomes `case_control` with corrected counts, and
#: `sample_size` changes only to their sum, for the same sample (`sample_size_scope` is kept).
REPLACEMENT_BUILD_INPUTS: dict[str, tuple[str, ...]] = {
    "source": ("checksum",),
    "scale": ("original_effect_scale", "original_sd", "original_sd_method", "stored_effect_scale"),
    "counts": ("sample_size_kind", "n_cases", "n_controls", "sample_size"),
}
#: The resolved filters the build applies. A repair keeps their values; a change in whether one
#: applies (a number to `NaN` or back) needs the declaration's `filter_evidence`. A floor moves only
#: upwards, and only as the entry's `moved_filters` declares it, `{column: new floor}`, with its
#: reason in `filter_evidence`: the owner's reviewed floor (27 December 2026, ADR 0046 §11). Such a
#: move is itself the change a replacement makes, so one may rebuild from its published source.
REPLACEMENT_FILTER_COLUMNS: tuple[str, ...] = ("maf_threshold", "info_score_threshold")
#: A study's licence. A replacement may correct it to its collection's licence table, from the old
#: blanket text or an earlier value of that table, and to nothing else; it is no build input, so it
#: is never a replacement's reason or in `repaired` (ADR 0046 §11, `licences.replacement_may_change`).
LICENSE_COLUMN: str = "license"
#: Where an Analysis's EAF comes from, which the engine records. A re-admission may set it (an
#: Analysis admitted because a panel's frequencies now stand in for its missing EAF); a
#: replacement keeps it, since a repaired source does not change where its EAF comes from.
EAF_SOURCE_COLUMN: str = "eaf_source"
#: The two columns that mark a row excluded. A bundle that has excluded nothing may have neither.
EXCLUSION_COLUMNS: tuple[str, ...] = ("exclude_from_build", "inclusion_reason")
#: The optional columns an increment's rows may bring to a bundle that predates them, in the order
#: they are added after its own, each with what a row that does not use it holds: how the engine
#: reads an absent column. A filter's is the literal `NaN`, since the engine refuses a blank one.
#: They let a bundle built from one kind of file take rows read another way (OGS-00009, #647).
FIRST_USE_ROW_COLUMNS: Mapping[str, str] = {
    "source_reader_capability": "", "source_assembly": "", "source_url": "", "downloaded_file": "",
    "info_score_threshold": "NaN", "imputation_score_column": "", "imputation_score_kind": "",
    "imputation_score_provenance": "", "maf_threshold": "NaN", "p_value_test": "",
    "sample_size_column_exclusion_reason": "", EAF_SOURCE_COLUMN: "",
}
#: Every column a fold may bring to a bundle without it: those, and the exclusion columns with the
#: first drop, blank for every other row.
FIRST_USE_COLUMNS: frozenset[str] = frozenset({*FIRST_USE_ROW_COLUMNS, *EXCLUSION_COLUMNS})
#: `source_genome_build` spellings, and the assembly each names.
GENOME_BUILD_ASSEMBLIES: Mapping[str, str] = {
    "grch38": "hg38", "hg38": "hg38", "grch37": "hg19", "hg19": "hg19",
}
#: What `build-dense-vcf` and `build-hybrid` take where neither the row nor the recipe names one.
ENGINE_DEFAULT_ASSEMBLY: str = "hg19"
#: What a blank `eaf_source` means, and what a bundle without the column holds (opengwasdb ADR 0123).
EAF_SOURCE_DEFAULT: str = "study"
#: What the engine reads a blank cell of these as, so a blank one and one that says it are the same.
BLANK_MEANS: Mapping[str, str] = {EAF_SOURCE_COLUMN: EAF_SOURCE_DEFAULT, "p_value_test": "wald_1df"}
#: What a source's repair, and its resolution, may change: the file and its checksums, the
#: resolution's outcome, and the scale and SD columns (ADR 0046 §9, §11). Any column on none of
#: these lists refuses, so a column added to the schema is kept until someone places it.
REPLACEMENT_CHANGEABLE_COLUMNS: frozenset[str] = frozenset({
    "analysis_index", "source_file", "source_reader_capability", "source_url", "source_bundle_id",
    "downloaded_file", "checksum_algorithm", "size_bytes",
    "assigned_ancestry", "ancestry_assignment_method",
    "imputation_score_column", "imputation_score_kind", "imputation_score_provenance", "inclusion_reason",
})

STATUSES: tuple[str, ...] = ("candidate", "accepted", "published", "withdrawn")
OPEN_STATUSES: frozenset[str] = frozenset({"candidate", "accepted"})
#: From `accepted` on, the owner's acceptance must be present and must match the bytes.
ACCEPTED_STATUSES: frozenset[str] = frozenset({"accepted", "published"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "candidate": frozenset({"candidate", "accepted", "withdrawn"}),
    "accepted": frozenset({"accepted", "published", "withdrawn"}),
    "published": frozenset({"published"}),
    "withdrawn": frozenset({"withdrawn"}),
}

#: `increment.yaml` keys the acceptance digest leaves out: they change after acceptance.
UNDIGESTED_KEYS: frozenset[str] = frozenset({"status", "acceptance", "accepted_warnings", "published"})
ACCEPTANCE_KEYS: tuple[str, ...] = ("accepted_by", "accepted_at", "reviewed_analysis_ids", "content_sha256")
PUBLISHED_KEYS: tuple[str, ...] = (
    "release_id", "source_release_id", "increment_release_id", "source_fingerprint", "published_at",
    "archive", "manifest_sha256", "exclusions_sha256",
)
#: The `published` key under which a publication records how its drops changed the bundle's
#: generated not-imputed declaration (#618): ``{sha256_before, removed, sha256_after}``
#: (:func:`not_imputed_change`). The register record's `increments` entry carries the same.
NOT_IMPUTED_EVIDENCE_KEY: str = "not_imputed"
NOT_IMPUTED_EVIDENCE_FIELDS: tuple[str, ...] = ("sha256_before", "removed", "sha256_after")
#: Present only when the Increment's own decisions added names (review blocker 5): the names, in
#: the table's order. ``sha256_before`` is then ``None`` where the bundle declared no table.
NOT_IMPUTED_ADDED_FIELD: str = "added"
#: The Increment's own Observed-Only decisions (``sidecars/not_imputed.json``): the Analyses it
#: admits whose completion must leave them Observed-Only, with why. Its Increment plan gives
#: the completion this file, and the fold adds its names to the bundle's table.
NOT_IMPUTED_NAME: str = Path(bundle_module.NOT_IMPUTED_SIDECAR).name
#: The attested keys of `source-record.json`, as ADR 0109 §9 names them.
SOURCE_RECORD_KEYS: tuple[str, ...] = (
    "rsid_conflict_policy", "source_assembly", "variant_reference_sha256", "reference_panel_sha256",
    "ld_panel_digest", "indexed_subsets", "attested_by", "evidence",
)
#: Keys whose value may be an explicit null: the build took no reference panel.
NULLABLE_SOURCE_RECORD_KEYS: frozenset[str] = frozenset({"reference_panel_sha256"})

CPRA_SOURCE_RECORD_VERSION = "0.4.0"
CPRA_SOURCE_RECORD_KEYS: tuple[str, ...] = (
    "format_version", "store_id", "release_id", "source_fingerprint", "cpra_normal_form", "dbsnp",
    "source_assembly", "variant_reference_sha256", "reference_panel_sha256", "dbsnp_inputs",
    "ld_panel_digest", "indexed_subsets", "attested_by", "evidence",
)
#: The keys a Dense Store's attestation does not take. Its Increment is pinned by the Store's own
#: Variant Axis, on which each row is placed whatever its source's assembly (opengwasdb ADR 0125 §2, §5).
DENSE_UNATTESTED_KEYS: frozenset[str] = frozenset({
    "source_assembly", "variant_reference_sha256", "reference_panel_sha256",
})
#: The layouts whose published Store the engine splices (opengwasdb ADR 0112, ADR 0125).
SPLICED_LAYOUTS: tuple[str, ...] = ("hybrid", "dense")
#: The provenance block, and the splice's lineage key, that count each added Analysis's rows with no
#: place on a Dense Store's fixed Variant Axis (opengwasdb ADR 0125 §2).
INCREMENT_ROWS_KEY: str = "increment_rows"
#: The derived dbSNP table version the engine reads (opengwasdb#541: version 1 withheld a disputed
#: CPRA, so the engine refuses it).
CPRA_DBSNP_TABLE_VERSION = 2
#: The logical inputs the engine consumes from a derived dbSNP table.
CPRA_DBSNP_INPUTS: frozenset[str] = frozenset(f"dbsnp/{name}" for name in (
    "provenance.json", "snv_key.npy", "snv_rsid.npy", "other_site.npy", "other_alleles_utf8.npy",
    "other_alleles_offsets.npy", "other_rsid.npy", "merged_rsid.npy", "merged_current_rsid.npy",
    "disputes.tsv.gz",
))

#: The per-Analysis sidecars the contract ties to an increment's rows (`bundle._check_quality_checks`).
ANCESTRY_SIDECAR: str = "sidecars/ancestry.tsv"
#: Sidecars with one row per Analysis (docs/release-metadata-schema.md), by file name; others may hold several.
ONE_ROW_SIDECARS: frozenset[str] = frozenset(Path(p).name for p in (
    bundle_module.QUALITY_CHECKS_SIDECAR, ANCESTRY_SIDECAR, "sidecars/sd_estimation.tsv",
    "sidecars/analysis_targets.tsv",
))
#: Columns of a sidecar row that name the Analysis rather than give evidence about it.
IDENTITY_COLUMNS: frozenset[str] = frozenset({"analysis_id", "source_analysis_id"})
#: A shared Hybrid's Increment names each row's Source Collection here (ADR 0046 §2), beside the
#: `source_snapshot.sources` that lists each collection with its snapshot.
SOURCE_COLLECTIONS_SIDECAR: str = "source_collections.tsv"
SOURCE_COLLECTIONS_COLUMNS: tuple[str, ...] = ("analysis_id", "source_collection_id")
#: What each entry of `source_snapshot.sources` records of its Source Collection.
SOURCE_KEYS: tuple[str, ...] = (
    "source_collection_id", "inventory_snapshot_id", "inventory_tsv_sha256", "preflight_report",
    "resolver_receipt", "resolver_receipt_sha256", "resolver", "collection_policy_digest", "redistribution", "rows",
)
#: What a Source Collection's redistribution terms say of republishing its data (ADR 0046 §6).
#: Only `permitted` enters a public Store.
REDISTRIBUTION_STATUSES: tuple[str, ...] = ("permitted", "refused", "unknown")
REDISTRIBUTION_KEYS: tuple[str, ...] = ("terms", "url", "read_on", "status")

@dataclass(frozen=True)
class DataSet:
    """One data set an exception to the one-source rule admits, by what its rows say of themselves.

    A row is the data set's when its ``analysis_id`` starts with `prefix`, or, for a published
    study, when it has each of the `columns` given.
    """

    name: str
    prefix: str | None = None
    columns: tuple[tuple[str, str], ...] = ()

    def holds(self, row: Mapping[str, str]) -> bool:
        if self.prefix is not None:
            return (row.get("analysis_id") or "").startswith(self.prefix)
        return bool(self.columns) and all((row.get(column) or "").strip() == value for column, value in self.columns)


#: The Stores that are not shared Hybrids and still take Analyses from several sources, with the
#: data sets the owner named for each (ADR 0046, amendment of 29 December 2026). It is code, not a
#: declaration a bundle can make: a Store or a data set joins it only by the owner's decision.
SEVERAL_SOURCE_STORES: Mapping[str, tuple[DataSet, ...]] = {
    "OGS-00009": (
        DataSet("ukb-b", prefix="ukb-b-"),
        DataSet("ukb-d", prefix="ukb-d-"),
        DataSet("ukb-a", prefix="ukb-a-"),
        DataSet("Mbatchou 2021 (PMID 34017140)", columns=(("publication_pmid", "34017140"),)),
        DataSet("Zoodsma 2025, N = 434,646 (PMID 41044249)",
                columns=(("publication_pmid", "41044249"), ("sample_size", "434646"))),
    ),
}

#: Sidecars an increment keeps to itself: inventory-scoped, not per-Analysis evidence, so never folded.
INCREMENT_LOCAL_SIDECARS: frozenset[str] = frozenset({
    "source_readiness.tsv", SOURCE_COLLECTIONS_SIDECAR,
    # The reviewed exclusions the drops were rendered under (manifest_generation.increment_drops, #647).
    "reviewed_exclusions.tsv", "reviewed_exclusion_configs.tsv",
})
#: The record of the repaired copies the rows read (#643): an increment carries a row for each of
#: its rows that reads one, and only those, so a replacement from an unrepaired source takes its
#: Analysis's row out. The fold creates the file in a bundle that has none.
SOURCE_REPAIRS_NAME: str = Path(bundle_module.SOURCE_REPAIRS_SIDECAR).name
#: The lifted files the rows read (ADR 0046 §3, #643), carried the same way.
SOURCE_LIFTS_NAME: str = Path(bundle_module.SOURCE_LIFTS_SIDECAR).name
#: The sidecars an increment may carry into a bundle that has none: the fold creates each, with
#: these columns, and a replaced row's line goes unless the increment carries one.
CREATED_BY_FOLD: Mapping[str, tuple[str, ...]] = {
    SOURCE_REPAIRS_NAME: bundle_module.SOURCE_REPAIRS_COLUMNS,
    SOURCE_LIFTS_NAME: bundle_module.SOURCE_LIFTS_COLUMNS,
}
#: The attested values of `source-record.json` whose `evidence` entry must say where each came from.
ATTESTED_VALUE_KEYS: tuple[str, ...] = tuple(k for k in SOURCE_RECORD_KEYS if k not in ("attested_by", "evidence"))

_DIRECTORY_RE = re.compile(r"\d{4}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class IncrementError(ValueError):
    """An increment that cannot be folded or read as declared."""


def directory_name(number: int) -> str:
    return f"{number:04d}"


def removal_code(number: int) -> str:
    """The exclusion code a drop records in the quality checks and exclusions sidecars."""
    return f"removed_in_increment_{directory_name(number)}"


def removed_reason(number: int, reason: str) -> str:
    """The `inclusion_reason` a dropped row takes in `analyses.tsv`."""
    return f"excluded: {removal_code(number)}: {reason}"


@dataclass(frozen=True)
class Increment:
    """One `increments/<nnnn>/` directory, read without judging it."""

    number: int
    root: Path
    document: dict[str, Any]

    @property
    def status(self) -> str | None:
        value = self.document.get("status")
        return value if isinstance(value, str) else None

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def drops(self) -> list[dict[str, Any]]:
        drops = self.document.get("drops") or []
        return [d for d in drops if isinstance(d, Mapping)] if isinstance(drops, list) else []

    @property
    def drop_ids(self) -> list[str]:
        return [str(d.get("analysis_id")) for d in self.drops]

    def _declared(self, key: str) -> list[Mapping[str, Any]]:
        value = self.document.get(key) or []
        return [e for e in value if isinstance(e, Mapping)] if isinstance(value, list) else []

    def _declared_ids(self, key: str) -> list[str]:
        return [
            str(a) for entry in self._declared(key)
            for a in (entry.get("analysis_ids") if isinstance(entry.get("analysis_ids"), list) else [])
        ]

    @property
    def replacements(self) -> list[Mapping[str, Any]]:
        """The declared replacements, each a fault with its ids (ADR 0046 §11)."""
        return self._declared(REPLACEMENTS_KEY)

    @property
    def replaced_ids(self) -> list[str]:
        return self._declared_ids(REPLACEMENTS_KEY)

    @property
    def readmissions(self) -> list[Mapping[str, Any]]:
        """The declared re-admissions, each a change with its ids (ADR 0046 §8)."""
        return self._declared(READMISSIONS_KEY)

    @property
    def readmitted_ids(self) -> list[str]:
        return self._declared_ids(READMISSIONS_KEY)

    @property
    def superseding_ids(self) -> frozenset[str]:
        """Every id whose bundle row the increment's own row takes the place of."""
        return frozenset([*self.replaced_ids, *self.readmitted_ids])

    @property
    def declares_correction(self) -> bool:
        """Whether `increment.yaml` has a `corrections` key, whatever its value."""
        return CORRECTIONS_KEY in self.document

    @property
    def analyses_path(self) -> Path:
        return record_files.stored(self.root / ANALYSES_FILE)

    @property
    def adds_rows(self) -> bool:
        return self.analyses_path.exists()

    @property
    def admits_rows(self) -> bool:
        """Whether any row enters the build: excluded audit rows plan no Store-writing step.

        The one predicate planning and publication share to choose the Steps an
        Increment runs and must record (ADR 0045 §6).
        """
        return any(
            not manifest.classify_exclusion(row.get(manifest.EXCLUDE_COLUMN), i, row.get("analysis_id", ""))
            for i, row in enumerate(self.rows()[1])
        )

    def rows(self) -> tuple[list[str], list[dict[str, str]]]:
        """The increment's rows; an increment that adds nothing has none."""
        if not self.adds_rows:
            return [], []
        header, body = _read_table(self.analyses_path)
        return header, [dict(zip(header, r)) for r in body]

    def as_bundle(self, parent: Bundle) -> Bundle:
        """The increment as a bundle of its own rows, so the bundle's row checks apply to it."""
        return Bundle(
            store_id=parent.store_id,
            root=self.root,
            release=parent.release,
            build=parent.build,
            analyses_path=self.analyses_path,
        )


def eligibility_errors(b: Bundle, *, opening: bool = True) -> list[str]:
    """Why `b` may not take an increment (ADR 0045 §1); empty when it may.

    The one predicate the contract and the emit share. Scope always applies;
    a validated Release Status applies to a bundle opening an increment.
    """
    errors: list[str] = []
    if not (b.layout in SPLICED_LAYOUTS and b.completes_own_store):
        errors.append(
            "only a Reference-Completed Hybrid or Dense release that completes its own Store takes an increment "
            f"(ADR 0045 §1); this bundle is {b.layout!r} {b.completion_state!r}"
            + (f" derived from {b.derived_from}" if b.derived_from else "")
        )
    observed = (b.validation or {}).get("observed")
    published = observed.get("format_version") if isinstance(observed, Mapping) else None
    if opening and b.layout == "dense" and published != CPRA_SOURCE_RECORD_VERSION:
        errors.append(
            f"a Dense Store takes an increment only at format {CPRA_SOURCE_RECORD_VERSION}, whose CPRAs its "
            f"Increment is built on (opengwasdb ADR 0125 §2); its Validation Record says {published!r}"
        )
    if opening and b.status != "validated":
        errors.append(f"an increment applies to a validated bundle; its Release Status is {b.status!r}")
    return errors


def increments_root(b: Bundle) -> Path:
    return b.root / INCREMENTS_DIRNAME


def scan(b: Bundle) -> tuple[list[Increment], list[str]]:
    """Every increment of `b`, in number order, and the entries that are not one."""
    root = increments_root(b)
    if not root.exists():
        return [], []
    if root.is_symlink() or not root.is_dir():
        return [], [f"{INCREMENTS_DIRNAME}/ must be a directory, not a symbolic link or a file"]
    found: list[Increment] = []
    problems: list[str] = []
    for entry in sorted(root.iterdir()):
        if entry.is_symlink() or not entry.is_dir() or not _DIRECTORY_RE.fullmatch(entry.name):
            problems.append(f"{INCREMENTS_DIRNAME}/{entry.name} is not a four-digit increment directory")
            continue
        try:
            document = _read_declaration(entry / INCREMENT_FILE)
        except IncrementError as exc:
            problems.append(f"{INCREMENTS_DIRNAME}/{entry.name}/{exc}")
            continue
        if document is None:
            problems.append(f"{INCREMENTS_DIRNAME}/{entry.name} has no {INCREMENT_FILE}")
            continue
        found.append(Increment(int(entry.name), entry, document))
    return found, problems


class _DeclarationLoader(yaml.SafeLoader):
    """Refuse a repeated key in a declared correction before PyYAML keeps only the last (#626).

    Only the `corrections` key and its entries are held to this, with their
    keys as SafeLoader constructs them: merges (`<<`) expanded and every key
    built by its own constructor, so a key repeated in a merged mapping,
    written both there and directly, or written in any form SafeLoader reads
    as the plain key, refuses too. Every other key of `increment.yaml` is read
    as `bundle._read_yaml` always reads it.
    """

    def _keys(self, node: yaml.MappingNode) -> list[tuple[Any, yaml.Node, yaml.Node]]:
        """`node`'s pairs with each key as SafeLoader will construct it: every one kept, none collapsed.

        This is SafeLoader's own construction, done early: construction runs
        `flatten_mapping` on these very nodes, a second run changes nothing,
        and a key node built here is the object construction reuses.
        """
        self.flatten_mapping(node)
        return [(self.construct_object(key), key, value) for key, value in node.value]

    def _once(self, keys: list[tuple[Any, yaml.Node, yaml.Node]], message: str) -> None:
        seen: set[Any] = set()
        for key, node, _ in keys:
            try:
                repeated = key in seen
            except TypeError:  # unhashable: construction refuses it as it always has
                continue
            if repeated:
                raise yaml.constructor.ConstructorError(None, None, message.format(key=key), node.start_mark)
            seen.add(key)

    def construct_document(self, node: yaml.Node) -> Any:
        if isinstance(node, yaml.MappingNode):
            named = [pair for pair in self._keys(node) if isinstance(pair[0], str) and pair[0] == CORRECTIONS_KEY]
            self._once(named, f"{INCREMENT_FILE} holds the key {{key!r}} twice")
            for _, _, value in named:
                for entry in value.value if isinstance(value, yaml.SequenceNode) else []:
                    if isinstance(entry, yaml.MappingNode):
                        self._once(self._keys(entry), "a correction holds the key {key!r} twice")
        return super().construct_document(node)


def _read_declaration(path: Path) -> dict[str, Any] | None:
    """`increment.yaml` read strictly, or None when it is absent; raises `IncrementError` when unreadable.

    The one read of a declaration, for `scan` and the digest alike: neither
    takes a read failure for a declaration.
    """
    document = bundle_module._read_yaml(path, loader=_DeclarationLoader)
    errors = [v for k, v in (document or {}).items() if isinstance(k, str) and k.startswith("__") and k.endswith("__")]
    if errors:
        raise IncrementError(f"{INCREMENT_FILE} cannot be read: {errors[0]}")
    return document


def load(b: Bundle) -> list[Increment]:
    """The increments of `b`, in number order; raises `IncrementError` naming any entry that is not one.

    A reader never drops what it cannot read: an unreadable declaration is not
    an absent one. `scan` returns the problems for the contract to report.
    """
    found, problems = scan(b)
    if problems:
        raise IncrementError(f"{b.store_id}: " + "; ".join(problems))
    return found


def get(b: Bundle, number: int) -> Increment:
    for inc in load(b):
        if inc.number == number:
            return inc
    raise IncrementError(f"{b.store_id} has no readable increment {directory_name(number)}")


def transition_errors(previous: Bundle, current: Bundle) -> list[str]:
    """How `current`'s increments moved from `previous`'s, against the lifecycle (ADR 0045 §2, §4)."""
    before, _ = scan(previous)
    after = {inc.number: inc for inc in scan(current)[0]}
    errors: list[str] = []
    for inc in before:
        name = directory_name(inc.number)
        now = after.get(inc.number)
        if now is None:
            errors.append(f"increment {name} was removed; an increment is never deleted, it is withdrawn")
            continue
        if inc.status in TRANSITIONS and now.status in TRANSITIONS:
            errors += [f"increment {name}: {e}" for e in validate_transition(inc.status, now.status)]
    return errors


def open_increment(b: Bundle) -> Increment | None:
    open_ = [inc for inc in load(b) if inc.is_open]
    return open_[0] if len(open_) == 1 else None


def validate_transition(before: str, after: str) -> list[str]:
    """Whether an increment may move from `before` to `after` (ADR 0045 §2)."""
    if before not in TRANSITIONS or after not in TRANSITIONS:
        return [f"increment status must be one of {', '.join(STATUSES)}; got {before!r} -> {after!r}"]
    if after not in TRANSITIONS[before]:
        return [f"increment status may not move from {before!r} to {after!r}; allowed: {sorted(TRANSITIONS[before])}"]
    return []


def declaration_sha256(document: Mapping[str, Any]) -> str:
    """The digest of `increment.yaml` without what changes after acceptance, in canonical JSON."""
    declared = {k: v for k, v in document.items() if k not in UNDIGESTED_KEYS}
    text = json.dumps(declared, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_sha256(directory: Path | str) -> str:
    """The digest the owner's acceptance names: every file of the increment, and its declaration.

    A sorted listing of ``<sha256>  <relative path>`` for every file except
    ``increment.yaml``, plus ``<sha256>  increment.yaml#declaration`` for the
    declaration's canonical digest. A symbolic link, or a declaration that is absent or unreadable, refuses.
    """
    root = Path(directory)
    lines: list[str] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise IncrementError(f"{root}: {relative} is a symbolic link; an increment holds only regular files")
        if not path.is_file() or relative == INCREMENT_FILE:
            continue
        # Named and hashed as plain text, so zipping a table changes no acceptance.
        lines.append(f"{record_files.sha256(path)}  {record_files.plain(relative).as_posix()}")
    try:
        document = _read_declaration(root / INCREMENT_FILE)
    except IncrementError as exc:
        raise IncrementError(f"{root}: {exc}") from None
    if document is None:
        raise IncrementError(f"{root} has no {INCREMENT_FILE}; the digest covers the declaration too")
    lines.append(f"{declaration_sha256(document)}  {INCREMENT_FILE}#declaration")
    lines.sort(key=lambda line: line.split("  ", 1)[1])
    return hashlib.sha256(("\n".join(lines) + "\n").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Reading tables byte-faithfully


def _read_table(path: Path) -> tuple[list[str], list[list[str]]]:
    """`bundle.read_sidecar_rows`, its refusal naming the file."""
    try:
        return bundle_module.read_sidecar_rows(path)
    except (OSError, UnicodeDecodeError, ValueError, csv.Error) as exc:
        raise IncrementError(f"{path} {exc}") from exc


def _lines(path: Path) -> list[str]:
    """`path`'s physical TSV records, the ones `bundle.read_sidecar_rows` reads.

    Only a newline ends a record: a line separator such as U+2028 inside a
    field stays in its row, where `str.splitlines` would cut it in two.
    """
    text = record_files.read_text(path)
    if text and not text.endswith("\n"):
        raise IncrementError(f"{path} does not end in a newline")
    return text.split("\n")[:-1]


def _excluded(row: Mapping[str, str], index: int) -> bool:
    """`manifest.classify_exclusion` of a row: a malformed flag raises, never reads as admitted."""
    return manifest.classify_exclusion(row.get("exclude_from_build"), index, row.get("analysis_id") or "")


# ---------------------------------------------------------------------------
# The contract


def _check_declaration(b: Bundle, inc: Increment) -> list[str]:
    where = f"increment {directory_name(inc.number)}"
    doc = inc.document
    errors: list[str] = []
    if doc.get("increment") != inc.number:
        errors.append(f"{where}: `increment` is {doc.get('increment')!r}, not its directory's number {inc.number}")
    if doc.get("store_id") != b.store_id:
        errors.append(f"{where}: `store_id` {doc.get('store_id')!r} is not {b.store_id!r}")
    status = doc.get("status")
    if status not in STATUSES:
        errors.append(f"{where}: status {status!r} is not one of {', '.join(STATUSES)}")
    for key in ("reason", "created_at"):
        if not isinstance(doc.get(key), str) or not doc[key].strip():
            errors.append(f"{where}: `{key}` must be a non-empty string")
    drops = doc.get("drops")
    if drops is None:
        drops = []
    if not isinstance(drops, list):
        errors.append(f"{where}: `drops` must be a list")
        drops = []
    defect = False
    seen: set[str] = set()
    for item in drops:
        if not isinstance(item, Mapping):
            errors.append(f"{where}: each drop must be a mapping with analysis_id, reason and defect")
            continue
        analysis_id, reason = item.get("analysis_id"), item.get("reason")
        if not isinstance(analysis_id, str) or not analysis_id:
            errors.append(f"{where}: a drop has no analysis_id")
        elif analysis_id in seen:
            errors.append(f"{where}: drops {analysis_id!r} twice")
        else:
            seen.add(analysis_id)
        if not isinstance(reason, str) or not reason.strip():
            errors.append(f"{where}: the drop of {analysis_id!r} has no reason")
        if not isinstance(item.get("defect"), bool):
            errors.append(f"{where}: the drop of {analysis_id!r} must say `defect: true` or `false`")
        defect = defect or item.get("defect") is True
    errors += _check_superseding_declaration(where, doc, seen)
    erratum = doc.get("erratum")
    replaces = bool(doc.get(REPLACEMENTS_KEY))
    if replaces and not (
        isinstance(erratum, Mapping)
        and all(isinstance(erratum.get(k), str) and erratum[k].strip() for k in ("issue", "text"))
    ):
        errors.append(
            f"{where}: every replacement is listed in a Release Erratum; `erratum` needs `issue` and `text` "
            "(ADR 0046 §11)"
        )
    elif defect and not (
        isinstance(erratum, Mapping)
        and all(isinstance(erratum.get(k), str) and erratum[k].strip() for k in ("issue", "text"))
    ):
        errors.append(f"{where}: a defect removal is a Release Erratum; `erratum` needs `issue` and `text` (ADR 0005)")
    if not inc.adds_rows and not drops:
        errors.append(f"{where}: declares no change: no analyses.tsv and no drops")
    if inc.adds_rows:
        try:
            if not _read_table(inc.analyses_path)[1]:
                errors.append(
                    f"{where}: analyses.tsv has no rows; an increment that adds nothing carries no analyses.tsv"
                )
        except IncrementError as exc:
            errors.append(f"{where}: {exc}")
    if inc.adds_rows:
        generator = doc.get("generator")
        if not isinstance(generator, Mapping) or not isinstance(generator.get("commands"), list) or not generator["commands"]:
            errors.append(f"{where}: an increment that adds rows records its `generator.commands`")
        if not isinstance(doc.get("source_snapshot"), Mapping):
            errors.append(f"{where}: an increment that adds rows records its `source_snapshot`")
    require = doc.get("require_added") or []
    if not isinstance(require, list) or not all(isinstance(x, str) for x in require):
        errors.append(f"{where}: `require_added` must be a list of analysis ids")
    warnings = doc.get("accepted_warnings") or []
    if not isinstance(warnings, list) or not all(
        isinstance(w, Mapping) and all(isinstance(w.get(k), str) and w[k] for k in ("message", "accepted_by", "accepted_at"))
        for w in warnings
    ):
        errors.append(f"{where}: each accepted warning needs `message`, `accepted_by` and `accepted_at`")
    published = doc.get("published")
    if status == "published":
        if not isinstance(published, Mapping) or any(k not in published for k in PUBLISHED_KEYS):
            errors.append(f"{where}: a published increment needs a `published` block with {', '.join(PUBLISHED_KEYS)}")
        else:
            for key in ("manifest_sha256", "exclusions_sha256"):
                if not isinstance(published[key], str) or not _SHA256_RE.fullmatch(published[key]):
                    errors.append(f"{where}: `published.{key}` is not a sha256")
            if NOT_IMPUTED_EVIDENCE_KEY in published:
                errors += [
                    f"{where}: `published.{NOT_IMPUTED_EVIDENCE_KEY}` {problem}"
                    for problem in not_imputed_evidence_errors(published[NOT_IMPUTED_EVIDENCE_KEY], inc.drop_ids)
                ]
    elif published not in (None, {}):
        errors.append(f"{where}: only a published increment carries a `published` block")
    return errors


def _check_superseding_declaration(where: str, doc: Mapping[str, Any], dropped: set[str]) -> list[str]:
    """`replacements` and `readmissions` are lists of entries, each naming its ids once (ADR 0046 §8, §11)."""
    errors: list[str] = []
    named: dict[str, str] = {}
    for key, noun in ((REPLACEMENTS_KEY, "replacement"), (READMISSIONS_KEY, "re-admission")):
        value = doc.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            errors.append(f"{where}: `{key}` must be a list")
            continue
        required = DECLARED_FIELDS[key]
        allowed = {*required, *OPTIONAL_DECLARED_FIELDS[key], "analysis_ids"}
        shape = f"each {noun} needs " + ", ".join(f"`{f}`" for f in required) + " and `analysis_ids`"
        inputs = {c for columns in REPLACEMENT_BUILD_INPUTS.values() for c in columns}
        for entry in value:
            ids = entry.get("analysis_ids") if isinstance(entry, Mapping) else None
            if (
                not isinstance(entry, Mapping)
                or not all(_declared_value_ok(f, entry.get(f)) for f in required)
                or not isinstance(ids, list) or not ids
                or not all(isinstance(a, str) and a for a in ids)
            ):
                errors.append(f"{where}: {shape}, a non-empty list of analysis ids")
                continue
            if extra := sorted(set(entry) - allowed):
                errors.append(f"{where}: a {noun} has unknown keys {extra}")
            for optional in OPTIONAL_DECLARED_FIELDS[key]:
                if optional == MOVED_FILTERS_KEY:
                    errors += _moved_filters_errors(where, entry)
                elif optional in entry and not _declared_value_ok(optional, entry[optional]):
                    errors.append(f"{where}: a {noun}'s `{optional}` must be non-empty text")
            for name in entry.get("repaired") or []:
                if name not in inputs:
                    errors.append(
                        f"{where}: `repaired` names {name!r}, which is not a build input "
                        f"({', '.join(sorted(inputs))})"
                    )
            for analysis_id in ids:
                if analysis_id in named:
                    errors.append(f"{where}: declares {analysis_id!r} twice")
                elif analysis_id in dropped:
                    errors.append(
                        f"{where}: declares {analysis_id!r} both a {noun} and a drop; "
                        "a replaced or re-admitted Analysis is not dropped"
                    )
                named[analysis_id] = noun
    return errors


def _declared_value_ok(field_name: str, value: object) -> bool:
    if field_name in LIST_DECLARED_FIELDS:
        # Empty only where the replacement moves a reviewed floor instead (`_moved_filters_errors`).
        return isinstance(value, list) and all(isinstance(v, str) and v for v in value)
    return isinstance(value, str) and bool(value.strip())


def _moved_filters_errors(where: str, entry: Mapping[str, Any]) -> list[str]:
    """`moved_filters` is ``{filter column: new floor}`` with its reason in `filter_evidence`, and an
    entry that names no repaired build input moves at least one filter (ADR 0046 §11)."""
    moved = entry.get(MOVED_FILTERS_KEY)
    if moved is None:
        return [] if entry.get("repaired") else [
            f"{where}: a replacement names no build input in `repaired` and moves no filter in `moved_filters`"]
    if not isinstance(moved, Mapping) or not moved:
        return [f"{where}: a replacement's `moved_filters` must map a filter column to its new floor"]
    errors = [
        f"{where}: `moved_filters` names {column!r}, which is not a resolved filter "
        f"({', '.join(REPLACEMENT_FILTER_COLUMNS)})"
        for column in moved if column not in REPLACEMENT_FILTER_COLUMNS
    ]
    errors += [
        f"{where}: `moved_filters` gives {column} {value!r}, which is not a floor"
        for column, value in moved.items() if _floor(value) is None
    ]
    if not _declared_value_ok("filter_evidence", entry.get("filter_evidence")):
        errors.append(f"{where}: a replacement that moves a filter says why in `filter_evidence`")
    return errors


def _whole(cell: str) -> int | None:
    """A recorded count read exactly, or ``None`` if it is not a non-negative whole number."""
    try:
        number = float(cell)
    except ValueError:
        return None
    return int(number) if number >= 0 and number == int(number) else None


def _floor(value: Any) -> float | None:
    """A floor read as a finite number, or ``None`` for blank, ``NaN``, an infinity or anything else."""
    if not isinstance(value, str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _moved_floor_errors(where: str, analysis_id: str, column: str, old: str, new: str, target: Any) -> list[str]:
    """A declared move is from one finite floor to a strictly higher one, the one declared (ADR 0046 §11).

    Blank or ``NaN`` on either side would turn the move into removing the filter, which no
    `moved_filters` declares (#643 F2 review): it is refused, whatever `filter_evidence` says.
    """
    before, after, declared = _floor(old), _floor(new), _floor(target)
    if before is None or after is None or declared is None:
        return [
            f"{where}: the replacement of {analysis_id!r} declares {column} moved to {target!r}, but a reviewed "
            f"floor moves between two numbers, and its row goes from {old!r} to {new!r}: a blank or NaN floor "
            "is no filter at all (ADR 0046 §11)"
        ]
    if after != declared:
        return [f"{where}: the replacement of {analysis_id!r} moves {column} to {new!r}, not the {target!r} its "
                "`moved_filters` declares"]
    if not after > before:
        return [f"{where}: the replacement of {analysis_id!r} moves {column} from {old!r} down to {new!r}: a "
                "reviewed floor moves only upwards (ADR 0046 §11)"]
    return []


def _numeric_filter(cell: str) -> bool:
    """Whether a resolved filter cell holds a floor (a number) rather than no filter (blank or ``NaN``)."""
    try:
        return float(cell) == float(cell)
    except ValueError:
        return False


def _changed_column_errors(where: str, analysis_id: str, header: Sequence[str], before: Mapping[str, str],
                           after: Mapping[str, str], entry: Mapping[str, Any],
                           tables: licences.Tables | None = None) -> list[str]:
    """Why a replacement's row is not the same Analysis repaired (ADR 0046 §11, #643); empty when it is."""
    kept = {column: kind for kind, columns in REPLACEMENT_KEPT_COLUMNS.items() for column in columns}
    inputs = {column for columns in REPLACEMENT_BUILD_INPUTS.values() for column in columns}
    changed = [
        column for column in header
        if (before.get(column, FIRST_USE_ROW_COLUMNS.get(column, "")) or BLANK_MEANS.get(column, ""))
        != (after.get(column) or BLANK_MEANS.get(column, ""))
    ]
    named = set(entry.get("repaired") or [])
    moved = entry.get(MOVED_FILTERS_KEY) if isinstance(entry.get(MOVED_FILTERS_KEY), Mapping) else {}
    errors: list[str] = []
    changed_inputs = set(changed) & inputs
    errors += [
        f"{where}: the replacement of {analysis_id!r} declares {column} moved to {moved[column]!r} in "
        f"`moved_filters`, but its row keeps {before.get(column, '')!r}"
        for column in sorted(set(moved) - set(changed)) if column in REPLACEMENT_FILTER_COLUMNS
    ]
    if not changed_inputs and moved and set(moved) & set(changed):
        pass  # the reviewed floor's move is the change (ADR 0046 §11, owner's decision of 27 December 2026)
    elif not changed_inputs:
        errors.append(
            f"{where}: the replacement of {analysis_id!r} changes none of its build inputs (its source's checksum, "
            "scale or case counts): a repair that changes nothing would publish the same Analysis (ADR 0046 §11)"
        )
    else:
        errors += [
            f"{where}: the replacement of {analysis_id!r} names {column} in `repaired`, but leaves it unchanged"
            for column in sorted(named - set(changed))
        ]
        errors += [
            f"{where}: the replacement of {analysis_id!r} changes {column}, a build input its declaration does "
            "not name in `repaired`"
            for column in sorted(changed_inputs - named)
        ]
    corrected = {"n_cases", "n_controls"} & set(changed)
    for column in changed:
        old, new = before.get(column, ""), after.get(column, "")
        if column == "sample_size_kind":
            if not corrected:
                errors.append(
                    f"{where}: the replacement of {analysis_id!r} changes sample_size_kind to {new!r} with no "
                    "corrected case count; only corrected counts make a sample case-control"
                )
            elif new != "case_control":
                errors.append(
                    f"{where}: the replacement of {analysis_id!r} changes sample_size_kind to {new!r}; corrected "
                    "case counts make it case_control"
                )
        elif column == "sample_size":
            cases, controls = _whole(after.get("n_cases", "")), _whole(after.get("n_controls", ""))
            if not corrected:
                errors.append(
                    f"{where}: the replacement of {analysis_id!r} changes sample_size with no corrected case "
                    "count; a total changes only to the sum of corrected counts for the same sample"
                )
            elif after.get("sample_size_kind") != "case_control" or cases is None or controls is None:
                errors.append(
                    f"{where}: the replacement of {analysis_id!r} changes sample_size to {new!r}, but its case "
                    "counts are not whole numbers of a case_control sample"
                )
            elif _whole(new) != cases + controls:
                errors.append(
                    f"{where}: the replacement of {analysis_id!r} changes sample_size to {new!r}, which is not "
                    f"its case counts' sum (n_cases + n_controls = {cases + controls})"
                )
        elif column in REPLACEMENT_FILTER_COLUMNS:
            if column in moved:
                errors += _moved_floor_errors(where, analysis_id, column, old, new, moved[column])
            elif _numeric_filter(old) and _numeric_filter(new):
                errors.append(
                    f"{where}: the replacement of {analysis_id!r} changes {column} from {old!r} to {new!r}: a "
                    "repair keeps the resolved filter, unless `moved_filters` declares a reviewed floor"
                )
            elif not entry.get("filter_evidence"):
                errors.append(
                    f"{where}: the replacement of {analysis_id!r} changes whether its {column} filter applies "
                    f"({old!r} to {new!r}); its declaration's `filter_evidence` says why"
                )
    for column in changed:
        if column in inputs or column in REPLACEMENT_FILTER_COLUMNS:
            continue
        if column in kept:
            errors.append(
                f"{where}: the replacement of {analysis_id!r} changes {column} ({kept[column]}): a different "
                "trait, sample or publication is a new Analysis with its own id (ADR 0046 §11)"
            )
        elif column == LICENSE_COLUMN:
            old, new = before.get(column, ""), after.get(column, "")
            why = "no licence table was read" if tables is None else licences.replacement_refusal(
                tables, analysis_id, old, new)
            if why is not None:
                errors.append(
                    f"{where}: the replacement of {analysis_id!r} changes license from {old!r} to {new!r}: a "
                    "replacement changes it only to the licence its collection's licence table gives the study, "
                    "from the collection's old blanket text or from a licence an earlier revision of that table "
                    f"gave it, and {why} (ADR 0046 §11)"
                )
        elif column == EAF_SOURCE_COLUMN:
            errors.append(
                f"{where}: the replacement of {analysis_id!r} changes {column}, where its EAF comes from: a "
                "replacement keeps it, and only a re-admission sets it (ADR 0046 §8, §11)"
            )
        elif column not in REPLACEMENT_CHANGEABLE_COLUMNS:
            errors.append(
                f"{where}: the replacement of {analysis_id!r} changes {column}, which is not on the list of "
                "columns a replacement may change (ADR 0046 §11)"
            )
    return errors


_REMOVED_RE = re.compile(r"excluded: removed_in_increment_(\d{4}):")


def _check_superseding(b: Bundle, inc: Increment, header: list[str], rows: list[dict[str, str]],
                       bundle_rows: Mapping[str, list[dict[str, str]]], admitted_in_bundle: set[str],
                       drop_owner: Mapping[str, int], *, registry: Path | None = None) -> list[str]:
    """An open increment replaces only admitted Analyses and re-admits only never-admitted audit rows.

    Each with its own admitted row, and the bundle's rows it supersedes kept in
    `superseded/` as they stand (ADR 0046 §8, §11). A replacement that fails
    resolution fails the increment: it never becomes a drop.
    """
    where = f"increment {directory_name(inc.number)}"
    errors: list[str] = []
    by_id = {r.get("analysis_id", ""): (i, r) for i, r in enumerate(rows)}
    failed = _failed_quality_checks(inc)
    entries = {
        a: entry for entry in (*inc.replacements, *inc.readmissions) for a in entry.get("analysis_ids") or []
    }
    named_in_release = _named_in_release(b, inc.readmitted_ids)
    tables: licences.Tables | None = None  # read once, when a replacement changes its licence
    for kind, ids in (("replacement", inc.replaced_ids), ("re-admission", inc.readmitted_ids)):
        verb = "replaces" if kind == "replacement" else "re-admits"
        for analysis_id in ids:
            held = bundle_rows.get(analysis_id) or []
            if not held:
                errors.append(f"{where}: {verb} {analysis_id!r}, which the bundle does not hold; a new id is an add")
                continue
            if analysis_id not in by_id:
                errors.append(f"{where}: declares {analysis_id!r} but carries no row for it")
                continue
            if kind == "replacement" and analysis_id not in admitted_in_bundle:
                errors.append(
                    f"{where}: replaces {analysis_id!r}, which the bundle does not admit; an excluded audit row "
                    "is re-admitted, not replaced"
                )
                continue
            if kind == "re-admission":
                if analysis_id in admitted_in_bundle:
                    errors.append(f"{where}: re-admits {analysis_id!r}, which the bundle admits; that is a replacement")
                    continue
                removed = _REMOVED_RE.match(held[0].get("inclusion_reason") or "")
                owner = drop_owner.get(analysis_id) or (int(removed.group(1)) if removed else None)
                if owner is not None:
                    errors.append(
                        f"{where}: {analysis_id!r} was dropped by increment {directory_name(owner)}; a dropped "
                        "Analysis never comes back by re-admission (ADR 0046 §8)"
                    )
                    continue
                if analysis_id in named_in_release and not entries[analysis_id].get("never_admitted"):
                    errors.append(
                        f"{where}: re-admits {analysis_id!r}, which release.yaml names; a removal made before "
                        "increments existed is recorded only there, and a removed Analysis never comes back by "
                        "re-admission (ADR 0046 §8). If it was never admitted, its declaration's `never_admitted` "
                        "says so"
                    )
                    continue
            index, new = by_id[analysis_id]
            if _excluded(new, index):
                errors.append(
                    f"{where}: the {kind} of {analysis_id!r} is refused at resolution ({new.get('inclusion_reason')}); "
                    "it fails the increment, and never becomes a drop (ADR 0046 §11)"
                )
                continue
            if failed.get(analysis_id):
                errors.append(
                    f"{where}: the {kind} of {analysis_id!r} is admitted, but its Quality Check "
                    f"{', '.join(failed[analysis_id])} failed; a failed check excludes the row, and it fails "
                    "the increment (ADR 0046 §11)"
                )
                continue
            if kind == "replacement":
                # A bundle without `eaf_source` holds the study's own; a replacement keeps that too.
                # A column the increment brings (`first_use_columns`) is compared against its default.
                columns = list(dict.fromkeys((*header, *new, EAF_SOURCE_COLUMN)))
                if tables is None and held[0].get(LICENSE_COLUMN, "") != new.get(LICENSE_COLUMN, ""):
                    # The registry's tables: a staged bundle's parent is emit's staging folder (#647).
                    directory = licences.directory_of_registry(registry or bundle_module.registry_of(b))
                    try:
                        tables = licences.load(directory)
                    except licences.LicenceTableError as exc:
                        errors.append(f"{where}: the licence tables cannot be read, so no replacement may "
                                      f"change its licence: {exc}")
                        return errors
                errors += _changed_column_errors(where, analysis_id, columns, held[0], new, entries[analysis_id],
                                                 tables)
    if not errors and inc.superseding_ids:
        errors += _check_superseded_copies(b, inc)
    return errors


def _named_in_release(b: Bundle, ids: Collection[str]) -> set[str]:
    """The ids among `ids` that the bundle's release.yaml names, as whole ids anywhere in its text.

    Before increments existed, an Analysis was removed by a forced rebuild, and only release.yaml's
    notes record it (OGS-00033's GCST90278111). Notes also name ids for other reasons, so a
    mention is a question the declaration answers (`never_admitted`), never proof of a removal.
    """
    try:
        text = (b.root / "release.yaml").read_text(encoding="utf-8")
    except OSError:
        return set()
    return named_in_text(text, ids)


def named_in_text(text: str, ids: Collection[str]) -> set[str]:
    """The ids among `ids` that `text` names as whole ids, as `_named_in_release` reads release.yaml."""
    # One pass: every whole token, a sentence's full stop taken off its end.
    tokens = {token.rstrip(".") for token in re.findall(r"[A-Za-z0-9._:-]+", text)}
    return set(ids) & tokens


def _failed_quality_checks(inc: Increment) -> dict[str, list[str]]:
    """``analysis_id -> the Quality Checks its row in the increment's quality_checks.tsv reports failed``.

    Empty when the increment carries no such sidecar, or one whose columns the
    sidecar check refuses on its own.
    """
    path = record_files.stored(inc.root / bundle_module.QUALITY_CHECKS_SIDECAR)
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        header, body = bundle_module.read_sidecar_rows(path)
    except (OSError, UnicodeDecodeError, ValueError, csv.Error):
        return {}
    leading = len(bundle_module.QUALITY_CHECK_LEADING_COLUMNS)
    if tuple(header[:leading]) != bundle_module.QUALITY_CHECK_LEADING_COLUMNS:
        return {}
    names = header[leading::2]
    return {
        values[0]: [n for n, v in zip(names, values[leading::2]) if v == "failed"]
        for values in body if values
    }


def superseded(b: Bundle, inc: Increment) -> dict[str, str]:
    """The bundle's rows `inc` supersedes, as its `superseded/` files hold them, by path relative to the increment.

    ``superseded/analyses.tsv`` with the bundle's header and each replaced or
    re-admitted Analysis's line, and ``superseded/sidecars/<name>`` for each
    sidecar holding a row of one of them: every line byte for byte, in the
    bundle's order. Pure; the emit writes them before the owner accepts the
    increment, so the acceptance digest covers them (ADR 0046 §11).
    """
    ids = inc.superseding_ids
    texts: dict[str, str] = {}
    for relative, path in [(ANALYSES_FILE, b.analyses_path),
                           *((f"{SIDECARS_DIRNAME}/{n}", p) for n, p in _sidecar_paths(b.root).items())]:
        lines = _lines(path)
        header = lines[0].split("\t")
        if "analysis_id" not in header:
            continue
        at = header.index("analysis_id")
        kept = [line for line in lines[1:] if line.split("\t")[at] in ids]
        if kept or relative == ANALYSES_FILE:
            texts[f"{SUPERSEDED_DIRNAME}/{relative}"] = "\n".join([lines[0], *kept]) + "\n"
    return texts


def _check_superseded_copies(b: Bundle, inc: Increment) -> list[str]:
    where = f"increment {directory_name(inc.number)}"
    try:
        expected = superseded(b, inc)
    except (IncrementError, OSError, ValueError) as exc:
        return [f"{where}: the rows it supersedes cannot be read: {exc}"]
    root = inc.root / SUPERSEDED_DIRNAME
    present = {
        record_files.plain(p.relative_to(inc.root)).as_posix() for p in root.rglob("*") if p.is_file() or p.is_symlink()
    } if root.is_dir() else set()
    errors = [f"{where}: {r} is not a row the bundle holds for what it supersedes" for r in sorted(present - set(expected))]
    for relative, text in expected.items():
        path = record_files.stored(inc.root / relative)
        if relative not in present:
            errors.append(
                f"{where}: keeps no {relative}: the bundle's rows a replacement or re-admission takes the place "
                "of stay in its increment (ADR 0046 §11)"
            )
            continue
        if path.is_symlink():
            errors.append(f"{where}: {relative} is a symbolic link")
            continue
        actual = record_files.read_text(path)
        if actual == text:
            continue
        lines = text.split("\n")
        header = lines[0].split("\t")
        at = header.index("analysis_id")
        found = {line.split("\t")[at]: line for line in actual.split("\n")[1:] if line}
        wrong = [line.split("\t")[at] for line in lines[1:] if line and found.get(line.split("\t")[at]) != line]
        target = "row" if relative.endswith(ANALYSES_FILE) and "sidecars" not in relative else "rows"
        errors.append(
            f"{where}: {relative} is not the bundle's {target} for "
            + (", ".join(map(repr, wrong)) if wrong else "what it supersedes, in the bundle's order")
        )
    return errors


def _check_acceptance(inc: Increment, row_ids: list[str]) -> list[str]:
    where = f"increment {directory_name(inc.number)}"
    if inc.status not in ACCEPTED_STATUSES:
        return []
    acceptance = inc.document.get("acceptance")
    if not isinstance(acceptance, Mapping) or any(
        not acceptance.get(k) for k in ACCEPTANCE_KEYS
    ):
        return [f"{where}: an {inc.status} increment needs the owner's `acceptance`: {', '.join(ACCEPTANCE_KEYS)}"]
    errors: list[str] = []
    reviewed = acceptance.get("reviewed_analysis_ids")
    expected = sorted({*row_ids, *inc.drop_ids})
    if not isinstance(reviewed, list) or sorted(map(str, reviewed)) != expected:
        errors.append(
            f"{where}: `acceptance.reviewed_analysis_ids` must be exactly the increment's rows and drops "
            f"({len(expected)} ids); it lists {len(reviewed) if isinstance(reviewed, list) else reviewed!r}"
        )
    try:
        actual = content_sha256(inc.root)
    except IncrementError as exc:
        return [*errors, f"{where}: {exc}"]
    if acceptance.get("content_sha256") != actual:
        errors.append(
            f"{where}: `acceptance.content_sha256` {acceptance.get('content_sha256')!r} is not the increment's "
            f"{actual}: its files or declaration changed after the owner accepted it"
        )
    return errors


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _nonblank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_canonical_cpra_form(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    sequence = value.get("sequence")
    return (
        set(value) == {"alleles", "signed_for", "indels", "sequence"}
        and value.get("alleles") == "ref_alt" and value.get("signed_for") == "alt"
        and value.get("indels") == "left_aligned" and isinstance(sequence, Mapping)
        and set(sequence) == {"assembly", "digest"}
        and sequence.get("assembly") == "GRCh38" and _is_sha256(sequence.get("digest"))
    )


def _is_cpra_dbsnp(value: object, normal_form: object) -> bool:
    if not isinstance(value, Mapping) or not isinstance(normal_form, Mapping):
        return False
    table = value.get("table")
    sequence = normal_form.get("sequence")
    return (
        set(value) == {"build", "reference", "table", "vcf_sha256", "merged_sha256"}
        and _nonblank(value.get("build")) and _nonblank(value.get("reference"))
        and _is_sha256(value.get("vcf_sha256")) and _is_sha256(value.get("merged_sha256"))
        and isinstance(table, Mapping) and isinstance(sequence, Mapping)
        and set(table) == {"format", "format_version", "sequence_digest"}
        and table.get("format") == "opengwasdb-dbsnp-rsids"
        and type(table.get("format_version")) is int and table["format_version"] == CPRA_DBSNP_TABLE_VERSION
        and table.get("sequence_digest") == sequence.get("digest")
    )


def _is_fingerprint(value: object) -> bool:
    return (
        isinstance(value, Mapping) and set(value) == {"algorithm", "sha256", "n_files"}
        and value.get("algorithm") == "opengwasdb-release-fingerprint-v1"
        and _is_sha256(value.get("sha256")) and type(value.get("n_files")) is int and value["n_files"] > 0
    )


def _dbsnp_input_errors(value: object, where: str) -> list[str]:
    if not isinstance(value, Mapping):
        return [f"{where} 'dbsnp_inputs' must map every consumed dbSNP input to its sha256"]
    missing = sorted(CPRA_DBSNP_INPUTS - value.keys())
    extra = sorted(value.keys() - CPRA_DBSNP_INPUTS)
    malformed = sorted(name for name, digest in value.items() if not _is_sha256(digest))
    return [
        f"{where} 'dbsnp_inputs' {kind}: {', '.join(names)}"
        for kind, names in (("missing inputs", missing), ("unknown inputs", extra), ("invalid sha256s", malformed))
        if names
    ]


def cpra_source_record_keys(layout: str | None) -> tuple[str, ...]:
    """The keys a 0.4.0 attestation of a Store of `layout` states."""
    unattested = DENSE_UNATTESTED_KEYS if layout == "dense" else frozenset()
    return tuple(key for key in CPRA_SOURCE_RECORD_KEYS if key not in unattested)


def cpra_source_record_errors(record: Mapping[str, Any], where: str, layout: str | None = "hybrid") -> list[str]:
    """Validate the 0.4.0 source identity, consumed pins and Registry subset metadata."""
    keys = cpra_source_record_keys(layout)
    errors = [f"{where} is missing {key!r}" for key in keys if key not in record]
    errors += [
        f"{where} does not take {key!r} for a Dense Store: its Increment is pinned by the Store's own Variant Axis "
        "(opengwasdb ADR 0125 §5)"
        for key in CPRA_SOURCE_RECORD_KEYS if key not in keys and key in record
    ]
    if "rsid_conflict_policy" in record:
        errors.append(f"{where} 0.4.0 does not take 'rsid_conflict_policy'; it records dbSNP identity")
    if record.get("format_version") != CPRA_SOURCE_RECORD_VERSION:
        errors.append(f"{where} 'format_version' must be {CPRA_SOURCE_RECORD_VERSION!r}")
    for key in ("store_id", "release_id", "attested_by"):
        if key in record and not _nonblank(record[key]):
            errors.append(f"{where} {key!r} must be a non-empty string")
    if "source_assembly" in keys and record.get("source_assembly") != "GRCh38":
        errors.append(f"{where} 'source_assembly' must match the GRCh38 reference assembly")
    if not _is_fingerprint(record.get("source_fingerprint")):
        errors.append(f"{where} 'source_fingerprint' must be the complete engine fingerprint")
    form = record.get("cpra_normal_form")
    if not _is_canonical_cpra_form(form):
        errors.append(f"{where} 'cpra_normal_form' must declare VCF-normalised ALT-signed GRCh38 keys")
    if not _is_cpra_dbsnp(record.get("dbsnp"), form):
        errors.append(f"{where} 'dbsnp' must give the source naming identity on the same sequence")
    errors.extend(_dbsnp_input_errors(record.get("dbsnp_inputs"), where))
    for key in ("variant_reference_sha256", "reference_panel_sha256", "ld_panel_digest"):
        if key not in keys:
            continue
        value = record.get(key)
        if (value is not None or key == "ld_panel_digest") and not _is_sha256(value):
            errors.append(f"{where} {key!r} must be a sha256" + ("" if key == "ld_panel_digest" else " or null"))
    attested = tuple(key for key in keys if key not in ("attested_by", "evidence"))
    errors.extend(_subset_and_evidence_errors(record, where, attested))
    return errors


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"duplicate JSON key {key!r}")
        found[key] = value
    return found


def _check_source_record(b: Bundle, inc: Increment) -> list[str]:
    where = f"increment {directory_name(inc.number)}"
    if inc.status not in ACCEPTED_STATUSES:
        return []
    path = inc.root / SOURCE_RECORD_FILE
    if path.is_symlink() or not path.is_file():
        return [f"{where}: an {inc.status} increment carries the owner-attested {SOURCE_RECORD_FILE} (ADR 0045 §6)"]
    try:
        text = path.read_text(encoding="utf-8")
        record = json.loads(text)
    except (OSError, ValueError) as exc:
        return [f"{where}: {SOURCE_RECORD_FILE} cannot be read: {exc}"]
    if not isinstance(record, Mapping):
        return [f"{where}: {SOURCE_RECORD_FILE} must be a JSON object"]
    observed = (b.validation or {}).get("observed")
    active_cpra = (
        inc.status == "accepted" and isinstance(observed, Mapping)
        and observed.get("format_version") == CPRA_SOURCE_RECORD_VERSION
    )
    label = f"{where}: {SOURCE_RECORD_FILE}"
    if active_cpra or "format_version" in record:
        try:
            record = json.loads(text, object_pairs_hook=_unique_json_object)
        except ValueError as exc:
            return [f"{label} cannot be read: {exc}"]
        errors = cpra_source_record_errors(record, label, b.layout)
        if record.get("store_id") != b.store_id:
            errors.append(f"{label} store_id disagrees with the Release Bundle")
        if inc.status == "accepted" and (
            not active_cpra or record.get("release_id") != observed.get("release_id")
        ):
            errors.append(f"{label} source release identity disagrees with the Validation Record")
        return errors
    errors = [
        f"{where}: {SOURCE_RECORD_FILE} is missing {key!r}" for key in SOURCE_RECORD_KEYS if key not in record
    ]
    for key in SOURCE_RECORD_KEYS:
        if key in record and record[key] is None and key not in NULLABLE_SOURCE_RECORD_KEYS:
            errors.append(f"{where}: {SOURCE_RECORD_FILE} {key!r} is null; only reference_panel_sha256 may be")
    if not isinstance(record.get("attested_by"), str) or not record["attested_by"].strip():
        errors.append(f"{where}: {SOURCE_RECORD_FILE} names no `attested_by`: an unattested fact is not a pin")
    for key in ("rsid_conflict_policy", "source_assembly", "ld_panel_digest"):
        if key in record and (not isinstance(record[key], str) or not record[key].strip()):
            errors.append(f"{where}: {SOURCE_RECORD_FILE} {key!r} must be a non-empty string, not {record[key]!r}")
    value = record.get("variant_reference_sha256")
    if "variant_reference_sha256" in record and not (isinstance(value, str) and _SHA256_RE.fullmatch(value)):
        errors.append(f"{where}: {SOURCE_RECORD_FILE} 'variant_reference_sha256' {value!r} is not a sha256")
    value = record.get("reference_panel_sha256")
    if value is not None and not (isinstance(value, str) and _SHA256_RE.fullmatch(value)):
        errors.append(
            f"{where}: {SOURCE_RECORD_FILE} 'reference_panel_sha256' {value!r} is neither null nor a sha256"
        )
    errors.extend(_subset_and_evidence_errors(record, label, ATTESTED_VALUE_KEYS))
    return errors


def _subset_and_evidence_errors(
    record: Mapping[str, Any], label: str, attested: tuple[str, ...],
) -> list[str]:
    errors: list[str] = []
    subsets = record.get("indexed_subsets")
    if "indexed_subsets" in record and not (
        isinstance(subsets, Mapping)
        and all(
            isinstance(v, Mapping)
            and all(isinstance(v.get(k), str) and v[k].strip() for k in ("variant_list_path", "overflow_only"))
            for v in subsets.values()
        )
    ):
        errors.append(
            f"{label} 'indexed_subsets' must map each name to its variant_list_path "
            "and overflow_only"
        )
    evidence = record.get("evidence")
    if "evidence" in record:
        if not isinstance(evidence, Mapping) or not evidence:
            errors.append(f"{label} 'evidence' must say where each attested value came from")
        else:
            for key in attested:
                said = evidence.get(key)
                if key == "indexed_subsets" and isinstance(said, Mapping) and isinstance(subsets, Mapping):
                    missing = [n for n in subsets if not (isinstance(said.get(n), str) and said[n].strip())]
                    if missing:
                        errors.append(f"{label} 'evidence' gives none for subsets {missing}")
                elif not (isinstance(said, str) and said.strip()):
                    errors.append(f"{label} 'evidence' gives none for {key!r}")
    return errors


def _check_sidecars(b: Bundle, inc: Increment, ids: list[str]) -> list[str]:
    where = f"increment {directory_name(inc.number)}"
    errors: list[str] = []
    sidecars = inc.root / SIDECARS_DIRNAME
    if sidecars.exists():
        for path in sorted(sidecars.iterdir()):
            name = record_files.plain(path).name
            relative = f"{SIDECARS_DIRNAME}/{name}"
            if not name.endswith(".tsv") or name in INCREMENT_LOCAL_SIDECARS:
                continue
            bundle_path = record_files.stored(b.root / relative)
            if name in CREATED_BY_FOLD:
                errors += (_check_source_repairs if name == SOURCE_REPAIRS_NAME else _check_source_lifts)(
                    where, inc, path)
                if not bundle_path.is_file():
                    continue  # the fold creates it
            if not bundle_path.is_file():
                errors.append(f"{where}: {relative} has no counterpart in the bundle, so it cannot fold")
                continue
            try:
                header, _ = _read_table(path)
                bundle_header, _ = _read_table(bundle_path)
            except IncrementError as exc:
                errors.append(f"{where}: {exc}")
                continue
            if header != bundle_header:
                errors.append(f"{where}: {relative}'s header is not the bundle's, so it cannot fold")
    if record_files.stored(b.root / ANCESTRY_SIDECAR).is_file() and ids:
        # Ruling 6: each added or refused Analysis carries its ancestry evidence.
        path = record_files.stored(inc.root / ANCESTRY_SIDECAR)
        present: set[str] = set()
        if path.is_file():
            try:
                header, body = _read_table(path)
            except IncrementError as exc:
                return [*errors, f"{where}: {exc}"]
            if "analysis_id" in header:
                present = {r[header.index("analysis_id")] for r in body}
                for r in body:
                    evidence = [v for c, v in zip(header, r) if c not in IDENTITY_COLUMNS]
                    if not any(v.strip() for v in evidence):
                        errors.append(
                            f"{where}: {r[header.index('analysis_id')]!r} has blank ancestry evidence in "
                            f"{ANCESTRY_SIDECAR}"
                        )
        errors += [f"{where}: no ancestry evidence for {a!r} in {ANCESTRY_SIDECAR}" for a in ids if a not in present]
    return errors


def _source_entry_errors(label: str, entry: Any, public: bool, made_on: str | None = None) -> list[str]:
    """One `source_snapshot.sources` entry's own errors: its keys, digests and terms."""
    if not isinstance(entry, Mapping):
        return [f"{label} is not a mapping"]
    errors = [f"{label} records no `{key}`" for key in SOURCE_KEYS if key not in entry]
    errors += [f"{label} records `{key}`, which a source does not" for key in entry if key not in SOURCE_KEYS]
    for key in ("source_collection_id", "inventory_snapshot_id", "preflight_report", "resolver_receipt"):
        if key in entry and not _nonblank(entry[key]):
            errors.append(f"{label} `{key}` is blank")
    for key in ("inventory_tsv_sha256", "resolver_receipt_sha256", "collection_policy_digest"):
        if key in entry and not _is_sha256(entry[key]):
            errors.append(f"{label} `{key}` is not a sha256")
    resolver = entry.get("resolver")
    if "resolver" in entry and not (isinstance(resolver, Mapping) and _is_sha256(resolver.get("settings_digest"))):
        errors.append(f"{label} `resolver` records no settings_digest")
    if "rows" in entry and not (type(entry["rows"]) is int and entry["rows"] > 0):
        errors.append(f"{label} `rows` is not a positive count; a source the increment takes no row from is not named")
    terms = entry.get("redistribution")
    if "redistribution" not in entry:
        return errors
    if not isinstance(terms, Mapping) or any(not _nonblank(terms.get(k)) for k in REDISTRIBUTION_KEYS):
        errors.append(
            f"{label} records no redistribution terms: {', '.join(REDISTRIBUTION_KEYS)} (ADR 0046 §6)"
        )
    elif terms["status"] not in REDISTRIBUTION_STATUSES:
        errors.append(f"{label} redistribution status {terms['status']!r} is not one of {', '.join(REDISTRIBUTION_STATUSES)}")
    elif public and terms["status"] != "permitted":
        errors.append(
            f"{label}'s redistribution terms are {terms['status']!r} ({terms['url']}, read {terms['read_on']}); "
            "only permitted enters a public Store (ADR 0046 §6)"
        )
    if isinstance(terms, Mapping) and _nonblank(terms.get("read_on")):
        try:
            read_on = _date.fromisoformat(str(terms["read_on"]))
        except ValueError:
            errors.append(f"{label} redistribution read_on {terms['read_on']!r} is not a date (YYYY-MM-DD)")
        else:
            if made_on is not None and read_on.isoformat() > made_on:
                errors.append(
                    f"{label}'s redistribution terms were read on {read_on}, after the Increment was made "
                    f"({made_on}): terms are read before the rows they admit (ADR 0046 §6)"
                )
    return errors


def _outside_the_exception(where: str, store_id: str, inc: Increment, data_sets: Sequence[DataSet]) -> list[str]:
    """The rows of `inc` that are in none of the data sets the owner's exception names for the Store."""
    try:
        _, rows = inc.rows()
    except IncrementError:
        return []  # `_check_rows` reports it
    outside = [r.get("analysis_id", "") for r in rows if not any(data_set.holds(r) for data_set in data_sets)]
    if not outside:
        return []
    return [
        f"{where}: {len(outside)} rows are in no data set the owner admitted to {store_id} ({outside[:10]}); it takes "
        f"{'; '.join(data_set.name for data_set in data_sets)}, and nothing else (ADR 0046, amendment of "
        "29 December 2026)"
    ]


def _check_sources(b: Bundle, inc: Increment, ids: list[str]) -> list[str]:
    """A shared Hybrid's Increment names each row's Source Collection, and lists each with its terms.

    So does an Increment of a Store the owner excepted from the one-source rule
    (`SEVERAL_SOURCE_STORES`), and each of its rows is one of the data sets named there.
    `source_snapshot.sources` lists the collections, each with its snapshot, receipt,
    digests and redistribution terms (ADR 0046 §2, §6); `sidecars/source_collections.tsv`
    names each row's. Refused: a row with no collection, or two; a row naming one the
    declaration does not list; a listed collection with no row, or a miscounted one; and in
    a public Store, a collection whose terms are not `permitted`. An increment from one
    Source Collection lists none, and carries no such sidecar.
    """
    where = f"increment {directory_name(inc.number)}"
    snapshot = inc.document.get("source_snapshot")
    sidecar = record_files.stored(inc.root / SIDECARS_DIRNAME / SOURCE_COLLECTIONS_SIDECAR)
    sources = snapshot.get("sources") if isinstance(snapshot, Mapping) else None
    shared = bundle_module.shared_hybrid_ancestry(b)
    excepted = SEVERAL_SOURCE_STORES.get(b.store_id)
    outside = _outside_the_exception(where, b.store_id, inc, excepted) if excepted else []
    if sources is None:
        if sidecar.exists():
            return [f"{where}: carries {SIDECARS_DIRNAME}/{SOURCE_COLLECTIONS_SIDECAR} but `source_snapshot` lists no `sources`"]
        if shared and ids:
            return [
                f"{where}: {b.store_id} is a shared Hybrid (release.yaml {bundle_module.SHARED_HYBRID_KEY}), so an "
                "Increment admitting rows names each Source Collection and its redistribution terms in "
                "`source_snapshot.sources` (ADR 0046 §2, §6)"
            ]
        if excepted and ids:
            return [
                *outside,
                f"{where}: {b.store_id} takes Analyses from several sources by the owner's exception, so an Increment "
                "admitting rows names each Source Collection and its redistribution terms in "
                "`source_snapshot.sources` (ADR 0046, amendment of 29 December 2026)"
            ]
        return []
    if not shared and not excepted:
        return [
            f"{where}: lists `source_snapshot.sources`, but {b.store_id} is not a shared Hybrid: release.yaml "
            f"declares no {bundle_module.SHARED_HYBRID_KEY}, so an Increment takes Analyses only from its one "
            "Source Collection (ADR 0046 §1)"
        ]
    if not isinstance(sources, list) or not sources:
        return [f"{where}: `source_snapshot.sources` must list each Source Collection the increment takes rows from"]
    errors: list[str] = list(outside)
    if shared and not _is_sha256(snapshot.get("shared_policy_digest")):
        errors.append(f"{where}: `source_snapshot.shared_policy_digest` is not a sha256 (ADR 0046 §2)")
    public = b.release.get("access_posture", "public") == "public"
    declared: dict[str, int] = {}
    for position, entry in enumerate(sources):
        label = f"{where}: source_snapshot.sources[{position}]"
        errors += _source_entry_errors(label, entry, public, str(inc.document.get("created_at") or "")[:10] or None)
        collection = entry.get("source_collection_id") if isinstance(entry, Mapping) else None
        if isinstance(collection, str) and collection:
            if collection in declared:
                errors.append(f"{label} names Source Collection {collection!r} again; one collection is one source")
            declared.setdefault(collection, entry.get("rows") if type(entry.get("rows")) is int else -1)
    if not sidecar.is_file():
        return [*errors, f"{where}: lists `source_snapshot.sources` but carries no {SIDECARS_DIRNAME}/{SOURCE_COLLECTIONS_SIDECAR} naming each row's"]
    try:
        header, body = _read_table(sidecar)
    except IncrementError as exc:
        return [*errors, f"{where}: {exc}"]
    if tuple(header) != SOURCE_COLLECTIONS_COLUMNS:
        return [*errors, f"{where}: {SIDECARS_DIRNAME}/{SOURCE_COLLECTIONS_SIDECAR}'s header is not {list(SOURCE_COLLECTIONS_COLUMNS)}"]
    named: dict[str, str] = {}
    counted: dict[str, int] = {}
    for analysis_id, collection in body:
        if analysis_id in named:
            errors.append(
                f"{where}: {analysis_id!r} is named under Source Collections {named[analysis_id]!r} and "
                f"{collection!r}; one Analysis comes from one"
            )
            continue
        named[analysis_id] = collection
        counted[collection] = counted.get(collection, 0) + 1
        if collection not in declared:
            errors.append(
                f"{where}: row {analysis_id!r} names Source Collection {collection!r}, which "
                "`source_snapshot.sources` does not list"
            )
    rows = set(ids)
    if unnamed := [a for a in ids if a not in named]:
        errors.append(f"{where}: rows {unnamed[:10]} name no Source Collection in {SOURCE_COLLECTIONS_SIDECAR}")
    if stray := sorted(set(named) - rows):
        errors.append(f"{where}: {SOURCE_COLLECTIONS_SIDECAR} names {stray[:10]}, which are not rows of the increment")
    for collection, count in declared.items():
        if counted.get(collection, 0) != count:
            errors.append(
                f"{where}: source_snapshot.sources records {count} rows from {collection!r}, and "
                f"{SOURCE_COLLECTIONS_SIDECAR} names {counted.get(collection, 0)}"
            )
    return errors


#: Where frozen Source Inventories are kept: ``<snapshot_id>.meta.yaml`` names its collection.
INVENTORY_DIRS: tuple[Path, ...] = (Path(__file__).resolve().parents[2] / "resources" / "inventories",)


def inventory_collection(snapshot_id: str, inventory_dirs: Sequence[Path] = INVENTORY_DIRS) -> str:
    """The Source Collection a frozen Source Inventory records (``source_collection_id`` in its meta.yaml)."""
    for directory in inventory_dirs:
        meta = record_files.stored(Path(directory) / f"{snapshot_id}.meta.yaml")
        if meta.is_file():
            document = yaml.safe_load(record_files.read_text(meta)) or {}
            collection = document.get("source_collection_id") if isinstance(document, Mapping) else None
            if _nonblank(collection):
                return str(collection)
            raise IncrementError(f"{meta} names no source_collection_id")
    raise IncrementError(
        f"no frozen Source Inventory {snapshot_id!r} in {', '.join(str(d) for d in inventory_dirs)}, so its "
        "Source Collection cannot be named"
    )


def store_sources(
    b: Bundle, increments: Sequence[Increment] | None = None, *, inventory_dirs: Sequence[Path] = INVENTORY_DIRS
) -> list[dict[str, Any]]:
    """The sources a Store holds Analyses from: its bundle's, then each published increment's (ADR 0046 §2).

    Each is ``{source_collection_id, inventory_snapshot_id, increment}``, with ``increment``
    ``None`` for the bundle's own Source Inventory. A collection a declaration does not name
    (the bundle's own, and a one-source Increment's) is named from its frozen inventory;
    one that cannot be named is refused, never returned blank.
    """
    snapshot_id = b.release.get("source_snapshot_id")
    found: list[dict[str, Any]] = [{
        "source_collection_id": inventory_collection(str(snapshot_id), inventory_dirs),
        "inventory_snapshot_id": snapshot_id, "increment": None,
    }]
    for inc in load(b) if increments is None else increments:
        if inc.status != "published":
            continue
        snapshot = inc.document.get("source_snapshot")
        if not isinstance(snapshot, Mapping):
            continue
        listed = snapshot.get("sources")
        for entry in listed if isinstance(listed, list) else [snapshot]:
            if isinstance(entry, Mapping):
                collection = entry.get("source_collection_id")
                found.append({
                    "source_collection_id": collection if _nonblank(collection)
                    else inventory_collection(str(entry.get("inventory_snapshot_id")), inventory_dirs),
                    "inventory_snapshot_id": entry.get("inventory_snapshot_id"),
                    "increment": inc.number,
                })
    return found


def _check_source_lifts(where: str, inc: Increment, path: Path) -> list[str]:
    """An increment's `source_lifts.tsv` describes its own rows: each named row's checksum is the lifted file."""
    try:
        header, body = _read_table(path)
        _rows_header, rows = inc.rows()
    except IncrementError as exc:
        return [f"{where}: {exc}"]
    checksums = {r.get("analysis_id", ""): r.get("checksum", "") for r in rows}
    return bundle_module.source_lifts_errors(
        f"{where}: {SIDECARS_DIRNAME}/{path.name}", header, body, checksums, "one of its rows")


def _check_source_repairs(where: str, inc: Increment, path: Path) -> list[str]:
    """An increment's `source_repairs.tsv` describes its own rows: each named row's checksum is the copy.

    Its Release Erratum says what a row read from a `z_to_beta` copy now is, in
    `bundle.Z_TO_BETA_WORDS` (#643).
    """
    try:
        header, body = _read_table(path)
        rows_header, rows = inc.rows()
    except IncrementError as exc:
        return [f"{where}: {exc}"]
    checksums = {r.get("analysis_id", ""): r.get("checksum", "") for r in rows}
    errors = bundle_module.source_repairs_errors(
        f"{where}: {SIDECARS_DIRNAME}/{path.name}", header, body, checksums, "one of its rows")
    converted = bundle_module.z_to_beta_ids(header, body)
    erratum = inc.document.get("erratum")
    text = erratum.get("text") if isinstance(erratum, Mapping) else None
    if converted and isinstance(text, str) and bundle_module.Z_TO_BETA_WORDS.casefold() not in text.casefold():
        errors.append(f"{where}: the erratum does not say the z_to_beta Analyses {converted[:10]} are now "
                      f"{bundle_module.Z_TO_BETA_WORDS!r}")
    return errors


def own_not_imputed(inc: Increment) -> dict[str, str]:
    """The Increment's own Observed-Only decisions, or ``{}`` (review blocker 5)."""
    path = inc.root / SIDECARS_DIRNAME / NOT_IMPUTED_NAME
    if not path.exists():
        return {}
    try:
        return bundle_module.read_not_imputed_table(path)
    except ValueError as exc:
        raise IncrementError(f"increment {directory_name(inc.number)}: {SIDECARS_DIRNAME}/{NOT_IMPUTED_NAME}: {exc}") from exc


def _check_own_not_imputed(b: Bundle, inc: Increment) -> list[str]:
    """``sidecars/not_imputed.json`` names only Analyses the Increment builds, each with a reason."""
    try:
        named = own_not_imputed(inc)
        _header, rows = inc.rows()
    except IncrementError as exc:
        return [str(exc)]
    if not named:
        return []
    if b.layout == "dense":
        return [
            f"increment {directory_name(inc.number)}: carries {SIDECARS_DIRNAME}/{NOT_IMPUTED_NAME}, and a Dense "
            "completion takes no such table: it would impute the Analyses named there"
        ]
    unbuilt = bundle_module.not_imputed_unbuilt(named, rows)
    if unbuilt:
        return [
            f"increment {directory_name(inc.number)}: {SIDECARS_DIRNAME}/{NOT_IMPUTED_NAME} names {', '.join(unbuilt)}, "
            "which it does not build: a completion leaves Observed-Only only what it holds"
        ]
    return []


def _check_tied_sidecars(b: Bundle, inc: Increment, ids: list[str], refused: list[str]) -> list[str]:
    """Rows the contract ties to `analyses.tsv` must be in the increment when the bundle carries them.

    `bundle._check_quality_checks` judges a quality-checks table that is
    present, and treats an absent one as valid; an increment whose bundle
    carries one must carry its own, or its added rows would fold without them.
    """
    where = f"increment {directory_name(inc.number)}"
    errors: list[str] = []
    if ids and record_files.stored(b.root / bundle_module.QUALITY_CHECKS_SIDECAR).is_file() and not (
        record_files.stored(inc.root / bundle_module.QUALITY_CHECKS_SIDECAR)
    ).is_file():
        errors.append(f"{where}: the bundle carries {bundle_module.QUALITY_CHECKS_SIDECAR}, so its rows need one too")
    if refused and record_files.stored(b.root / bundle_module.EXCLUSIONS_SIDECAR).is_file() and not (
        record_files.stored(inc.root / bundle_module.EXCLUSIONS_SIDECAR)
    ).is_file():
        errors.append(
            f"{where}: the bundle carries {bundle_module.EXCLUSIONS_SIDECAR}, so its refused rows "
            f"{refused[:5]} need one too"
        )
    return errors


def first_use_columns(header: Sequence[str], bundle_header: Sequence[str]) -> tuple[str, ...] | None:
    """The columns an increment's `header` adds after the bundle's own; `None` when it does not fit.

    A bundle older than an optional column holds none, so the first increment whose rows
    need it brings it, last and in `FIRST_USE_ROW_COLUMNS`' order, and the fold adds it to
    the bundle with every older row at that column's default.
    """
    own = len(bundle_header)
    added = tuple(header[own:])
    fits = list(header[:own]) == list(bundle_header) and added == tuple(
        c for c in FIRST_USE_ROW_COLUMNS if c in added and c not in bundle_header
    )
    return added if fits else None


def header_fits(header: Sequence[str], bundle_header: Sequence[str], *, open_: bool) -> bool:
    """Whether an increment's `analyses.tsv` header folds into a bundle with `bundle_header`.

    The bundle's own, exactly; or the bundle's with columns at their first use
    (`first_use_columns`). A closed increment may also predate a column a later fold brought
    (`FIRST_USE_COLUMNS`), and a withdrawn one may have brought a column no fold ever did, so
    those are left out of a closed one's comparison; `_check_folded` holds a published one's
    cells to the bundle.
    """
    if first_use_columns(header, bundle_header) is not None:
        return True
    own, bundles = ([c for c in columns if c not in FIRST_USE_COLUMNS] for columns in (header, bundle_header))
    return not open_ and own == bundles


def _assembly_errors(where: str, build: Mapping[str, Any], row: Mapping[str, str]) -> str | None:
    """Why the build would read `row` on another assembly than its file's; `None` when it would not.

    The engine takes the row's `source_assembly`, else the Build Recipe's, else hg19, and never reads
    `source_genome_build`: a GRCh38 file under an hg19 default would be lifted over twice.
    """
    options: dict[str, Any] = {}
    for key, value in ((build.get("build") or {}).get("options") or {}).items():
        name, inline, text = bundle_module.normalize_option_key(key).partition("=")  # `flag=value: true` is one token
        options[name] = text if inline else value
    named = (row.get("source_assembly") or "").strip() or str(options.get("source-assembly") or "")
    reader = (row.get("source_reader_capability") or "").strip() or options.get("source-reader-capability")
    if not named and reader == bundle_module.COLUMN_MAP_CAPABILITY:
        return None  # with no assembly from either, the engine takes its Column Map's own build
    effective = named or (ENGINE_DEFAULT_ASSEMBLY if build.get("layout") in ("dense", "hybrid") else "")
    declared = (row.get("source_genome_build") or "").strip()
    read, held = (GENOME_BUILD_ASSEMBLIES.get(v.lower()) for v in (effective, declared))
    if not effective or not declared or (read is not None and read == held):
        return None
    return (f"{where}: row {row.get('analysis_id')!r} is {declared} but would be read as {effective}; "
            "its `source_assembly` must name its file's assembly")


def _check_rows(b: Bundle, inc: Increment, bundle_header: list[str], registered: set[str],
                admitted_in_bundle: set[str]) -> tuple[list[str], list[str], set[str]]:
    """Errors, the increment's row ids, and those it admits."""
    where = f"increment {directory_name(inc.number)}"
    if not inc.adds_rows:
        return [], [], set()
    try:
        header, rows = inc.rows()
    except IncrementError as exc:
        return [f"{where}: {exc}"], [], set()
    errors: list[str] = []
    if not header_fits(header, bundle_header, open_=inc.is_open):
        errors.append(f"{where}: analyses.tsv columns are not the bundle's columns in the bundle's order")
    ids = [r.get("analysis_id", "") for r in rows]
    admitted = {r.get("analysis_id", "") for i, r in enumerate(rows) if not _excluded(r, i)}
    duplicates = sorted({a for a in ids if ids.count(a) > 1})
    errors += [f"{where}: analysis_id {a!r} appears twice" for a in duplicates]
    if inc.status != "published":
        declared = inc.superseding_ids
        errors += [
            f"{where}: analysis_id {a!r} is already in the bundle; a replace or a re-admission is declared "
            f"in `{REPLACEMENTS_KEY}` or `{READMISSIONS_KEY}` (ADR 0046 §8, §11)"
            for a in ids if a in registered and a not in declared
        ]
    for i, r in enumerate(rows):
        if _excluded(r, i) and not (r.get("inclusion_reason") or "").strip():
            errors.append(f"{where}: refused row {r.get('analysis_id')!r} has no inclusion_reason")
        misread = _assembly_errors(where, b.build, r) if inc.is_open and not _excluded(r, i) else None
        if misread:
            errors.append(misread)
    sub = inc.as_bundle(b)
    row_errors, _ = bundle_module._check_analyses(sub, bundle_module._analyses_reader(sub))
    errors += [f"{where}: {e}" for e in row_errors]
    errors += [f"{where}: {e}" for e in bundle_module._check_quality_checks(sub, bundle_module._analyses_reader(sub))]
    for required in inc.document.get("require_added") or []:
        if required not in admitted:
            errors.append(f"{where}: require_added {required!r} is not an admitted row")
    return errors, ids, admitted


def _check_drops(inc: Increment, ids: list[str], admitted_in_bundle: set[str]) -> list[str]:
    """An open increment drops only Analyses the bundle admits, and none it adds itself.

    A published increment is held to its fold instead, and a withdrawn one's
    drops are history: a retry may already have published them.
    """
    where = f"increment {directory_name(inc.number)}"
    if not inc.is_open:
        return []
    errors = [f"{where}: drops {a!r}, which it also adds" for a in inc.drop_ids if a in ids]
    errors += [
        f"{where}: drop {a!r} is not an admitted Analysis of the bundle"
        for a in inc.drop_ids if a not in admitted_in_bundle and a not in ids
    ]
    return errors


def rescaled_since(b: Bundle, increments: Sequence[Increment]) -> dict[int, dict[str, dict[str, str]]]:
    """For each published increment, the scale columns effect-scale corrections published after it set, by id.

    An accepted effect-scale correction gives the rows the Store held when it was
    published their corrected scale columns in the bundle, and changes no other
    cell (ADR 0046 §10). A row an increment published later keeps what it
    declared: OGS-00011 is rescaled, then spliced with replacements of rescaled
    Analyses. Each correction is placed as :func:`correction_placements` says.
    """
    published, placed = correction_placements(b, increments)
    overlays: dict[int, dict[str, dict[str, str]]] = {inc.number: {} for inc in published}
    for entry, count in placed:
        for inc in published[:count]:
            for item in entry.get("rescaled") or []:
                if isinstance(item, Mapping) and isinstance(item.get("to"), Mapping):
                    overlays[inc.number].setdefault(str(item.get("analysis_id")), {}).update(
                        {str(k): str(v) for k, v in item["to"].items()})
    return overlays


def _rebuilt_releases(b: Bundle) -> dict[str, int]:
    """How many increments were published before each release built again from source (ADR 0037, amended)."""
    from ogstores import amendment

    block = (b.validation if isinstance(b.validation, Mapping) else {}).get(amendment.RECOMPLETION_BLOCK)
    return dict((block if isinstance(block, Mapping) else {}).get(amendment.REBUILT_RELEASES) or {})


def correction_placements(
    b: Bundle, increments: Sequence[Increment]
) -> tuple[list[Increment], list[tuple[Mapping[str, Any], int]]]:
    """The published increments in order, and each accepted effect-scale correction with how many preceded it.

    Publication order (ADR 0046 §10, §11): a correction applies to the rows the Store held
    when it was published, so to the bundle's own rows and those of the increments published
    before it, never to a row an increment published after it. Each correction is placed by
    the release it rescaled (`replaced_release_id`): one an increment published
    (`published.release_id`) or was spliced onto (`source_release_id`), or an earlier
    correction's, or one built again from source, whose Validation Record says how many
    preceded it. Else by the release it published, where an increment was spliced onto
    that: a correction before the first increment rescaled the release Phase A built, which
    no increment names. Later corrections come last. With no increment published, every
    correction precedes none. A correction that cannot be placed while increments are
    published is refused.
    """
    from ogstores.correction_review import CorrectionReviewRefused, effect_scale_history

    try:
        history = effect_scale_history(b.validation if isinstance(b.validation, Mapping) else None)
    except CorrectionReviewRefused as exc:
        raise IncrementError(str(exc)) from exc
    published = sorted((inc for inc in increments if inc.status == "published"), key=lambda inc: inc.number)
    if not published:
        return published, [(entry, 0) for entry in history]
    blocks = [inc.document.get("published") or {} for inc in published]
    # How many increments were published before each release.
    before: dict[str, int] = {}
    for count, block in enumerate(blocks):
        if isinstance(block, Mapping):
            if block.get("source_release_id"):
                before.setdefault(str(block["source_release_id"]), count)
            if block.get("release_id"):
                before[str(block["release_id"])] = count + 1
    placed: list[tuple[Mapping[str, Any], int]] = []
    for release_id, count in _rebuilt_releases(b).items():
        before.setdefault(release_id, count)
    for entry in history:
        rescaled_on, published_as = str(entry.get("replaced_release_id")), str(entry.get("release_id"))
        if rescaled_on not in before and published_as in before:
            rescaled_on = published_as
        if rescaled_on not in before:
            raise IncrementError(
                f"the effect-scale correction {entry.get('release_id')!r} rescaled release {rescaled_on!r}, which "
                "no published increment, the release they were spliced onto, a rebuild or an earlier correction made, so "
                "which increments' rows it corrected is unknown"
            )
        count = before[rescaled_on]
        before.setdefault(published_as, count)
        placed.append((entry, count))
    return published, placed


def row_publications(published: Sequence[Increment]) -> dict[str, int]:
    """How many increments had been published when each Analysis's current row was: 0 for the bundle's own.

    A row an increment admits, re-admits or replaces is that increment's from its publication
    on, so a correction placed before it (:func:`correction_placements`) does not govern it.
    """
    since: dict[str, int] = {}
    for position, inc in enumerate(published, start=1):
        try:
            _, rows = inc.rows() if inc.adds_rows else (None, [])
        except IncrementError:
            continue
        for row in rows:
            try:
                admitted = not _excluded(row, 0)
            except ValueError:
                continue  # the contract names a malformed flag
            if row.get("analysis_id") and admitted:
                since[row["analysis_id"]] = position
    return since


def _as_folded(row: Mapping[str, str], rescaled: Mapping[str, Mapping[str, str]]) -> dict[str, str]:
    """An increment's row as the bundle holds it after the corrections published since: its scale columns theirs."""
    expected = {k: v for k, v in row.items() if k != "analysis_index"}
    expected.update({k: v for k, v in rescaled.get(row.get("analysis_id", ""), {}).items() if k in expected})
    return expected


def _check_folded(b: Bundle, inc: Increment, bundle_rows: dict[str, list[dict[str, str]]],
                  bundle_order: list[str], later_drops: dict[str, int],
                  superseded: Collection[str] = (),
                  rescaled: Mapping[str, Mapping[str, str]] | None = None) -> tuple[list[str], list[int]]:
    """A published increment's rows are in the bundle, as declared, and its drops are excluded.

    Returns the errors and the positions its rows hold in `analyses.tsv`, which
    the caller holds to increment order across increments. A row a later
    declared correction replaced (`superseded`) stays in this increment as its
    predecessor's evidence, and is not looked for in the bundle.
    """
    where = f"increment {directory_name(inc.number)}"
    errors: list[str] = []
    try:
        _, rows = inc.rows()
    except IncrementError as exc:
        return [f"{where}: {exc}"], []
    positions: list[int] = []
    for r in rows:
        analysis_id = r.get("analysis_id", "")
        if analysis_id in superseded:
            continue
        found = bundle_rows.get(analysis_id) or []
        # `rescaled`: the effect-scale corrections published after this increment (`rescaled_since`).
        expected = _as_folded(r, rescaled or {})
        for column in FIRST_USE_COLUMNS - expected.keys():
            if found and column in found[0]:
                expected[column] = FIRST_USE_ROW_COLUMNS.get(column, "")  # folded before its first use
        if analysis_id in later_drops:
            expected["exclude_from_build"] = "true"
            expected.pop("inclusion_reason", None)
        matching = [
            f for f in found
            if {k: v for k, v in f.items() if k != "analysis_index" and not (
                analysis_id in later_drops and k == "inclusion_reason")} == expected
        ]
        if len(matching) != 1:
            errors.append(f"{where} row {analysis_id!r} is not folded into analyses.tsv as declared")
            continue
        positions.append(bundle_order.index(analysis_id))
    if positions != sorted(positions):
        errors.append(f"{where}: its rows are not in analyses.tsv in its order")
    for drop in inc.drops:
        analysis_id = drop.get("analysis_id")
        found = bundle_rows.get(str(analysis_id)) or []
        reason = removed_reason(inc.number, str(drop.get("reason")))
        if not any(_excluded(f, 0) and f.get("inclusion_reason") == reason for f in found):
            errors.append(f"{where}: drop {analysis_id!r} is not excluded in analyses.tsv with {reason!r}")
    return errors, positions


def check(b: Bundle, registry_root: Path | str | None = None) -> list[str]:
    """Every error in `b`'s increments; empty when it has none or all are valid (ADR 0045 §4).

    An increment with a `corrections` key is refused, whatever its value: no route applies one yet.
    """
    return _contract(b, corrections=None, registry_root=registry_root).errors


@dataclass(frozen=True)
class _Contract:
    """The contract's verdict, and the bundle rows it judged, for `ogstores.correction` to reuse."""

    errors: list[str]
    header: list[str]
    rows: list[dict[str, str]]
    admitted: frozenset[str]


def _contract(b: Bundle, *, corrections: Mapping[int, frozenset[str]] | None,
              withdrawn: Mapping[int, frozenset[str]] | None = None,
              registry_root: Path | str | None = None) -> _Contract:
    """The contract, with the corrections `ogstores.correction` validated, or none (`check`).

    `corrections` maps a number to the ids that increment's validated
    declaration replaces. Only those ids are spared §2's refusal of an id
    already held, and a published increment's row a later published
    correction replaced is not looked for. With `None`, any `corrections`
    key refuses. `withdrawn` maps a withdrawn increment's number to the ids
    its well-formed declaration names and its rows carry: they are spared
    §2's refusal and nothing else, so the withdrawn history is kept.
    """
    increments, errors = scan(b)
    if not increments and not errors:
        return _Contract([], [], [], frozenset())
    errors += eligibility_errors(b, opening=any(inc.is_open for inc in increments))
    numbers = [inc.number for inc in increments]
    if numbers != list(range(1, len(numbers) + 1)):
        errors.append(f"increments are numbered from 1 with no gaps; found {[directory_name(n) for n in numbers]}")
    open_ = [inc for inc in increments if inc.is_open]
    if len(open_) > 1:
        errors.append(f"a bundle has at most one open increment; {[directory_name(i.number) for i in open_]} are open")
    for earlier, later in zip(increments, increments[1:]):
        if earlier.is_open and later.status == "published":
            errors.append(
                f"increment {directory_name(later.number)} is published while "
                f"{directory_name(earlier.number)} is still open"
            )

    try:
        header, body = _read_table(b.analyses_path)
    except (IncrementError, OSError) as exc:
        return _Contract([*errors, f"increments cannot be checked against analyses.tsv: {exc}"], [], [], frozenset())
    rows = [dict(zip(header, r)) for r in body]
    bundle_rows: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        bundle_rows.setdefault(r.get("analysis_id", ""), []).append(r)
    order = [r.get("analysis_id", "") for r in rows]
    admitted = {r.get("analysis_id", "") for i, r in enumerate(rows) if not _excluded(r, i)}

    registered = set(order)
    published_numbers = {inc.number for inc in increments if inc.status == "published"}
    try:
        rescaled = rescaled_since(b, increments)
    except IncrementError as exc:
        errors.append(str(exc))
        rescaled = {}
    drop_owner: dict[str, int] = {}
    for inc in increments:
        if inc.status == "published":
            for analysis_id in inc.drop_ids:
                drop_owner[analysis_id] = inc.number

    last_position = -1
    for inc in increments:
        errors += _check_declaration(b, inc)
        if inc.declares_correction and inc.superseding_ids:
            errors.append(
                f"increment {directory_name(inc.number)} declares a correction beside replacements or "
                "re-admissions; a correction stands alone (ADR 0045, 17 December amendment)"
            )
        if corrections is None and inc.declares_correction:
            errors.append(
                f"increment {directory_name(inc.number)} declares a correction (`{CORRECTIONS_KEY}`); no route "
                "applies one yet (ADR 0045, 17 December amendment; #626), so it may only be rehearsed in memory"
            )
        # An open increment's ids must be new to the bundle and to every earlier increment.
        others = registered | {
            a for other in increments if other.number < inc.number and other.status != "withdrawn"
            for a in _safe_ids(other)
        }
        replacing = (corrections or {}).get(inc.number, frozenset())
        if inc.status == "withdrawn":
            # Its declared replacements and re-admissions that its rows carry, and its adds a
            # later verified publication admitted, as for a withdrawn correction (#626, #643).
            carried = frozenset(_safe_ids(inc))
            replacing = (withdrawn or {}).get(inc.number, frozenset()) | (
                frozenset(inc.superseding_ids) & carried) | admitted_later(b, increments, inc.number, carried)
        row_errors, ids, added = _check_rows(b, inc, header, others - replacing, admitted)
        errors += row_errors
        errors += _check_drops(inc, ids, admitted)
        if inc.is_open and inc.superseding_ids:
            # Run on an absent or empty table too: each declared id names its missing row.
            try:
                _, inc_rows = inc.rows() if inc.adds_rows else ([], [])
            except IncrementError:
                inc_rows = []
            errors += _check_superseding(b, inc, header, inc_rows, bundle_rows, admitted, drop_owner,
                                         registry=bundle_module.registry_of(b, registry_root))
        errors += _check_sidecars(b, inc, ids)
        errors += _check_sources(b, inc, ids)
        errors += _check_own_not_imputed(b, inc)
        errors += _check_tied_sidecars(b, inc, ids, [a for a in ids if a not in added])
        errors += _check_acceptance(inc, ids)
        errors += _check_source_record(b, inc)
        if inc.status == "published":
            later = {a: n for a, n in drop_owner.items() if n > inc.number}
            superseded_ids = {
                a for n, replaced in (corrections or {}).items() if n > inc.number and n in published_numbers
                for a in replaced
            } | {
                a for other in increments if other.number > inc.number and other.status == "published"
                for a in other.superseding_ids
            }
            fold_errors, positions = _check_folded(b, inc, bundle_rows, order, later, superseded_ids,
                                                   rescaled.get(inc.number))
            errors += fold_errors
            if positions and positions[0] <= last_position:
                errors.append(
                    f"increment {directory_name(inc.number)}: its rows are not in analyses.tsv after the rows "
                    "of every earlier increment"
                )
            last_position = max([last_position, *positions])
    return _Contract(errors, header, rows, frozenset(admitted))


def admitted_later(b: Bundle, increments: list[Increment], number: int,
                   carried: frozenset[str]) -> frozenset[str]:
    """The ids withdrawn increment `number` carried that the bundle holds only from a later ordinary publication.

    Withdrawal is the remedy for a mixture or a refused increment, so its
    ordinary new add stays free once a later published increment admits or
    refuses that id. The admission is proved here: the later increment
    declares no correction, and the bundle's one row for the id is that
    increment's row, apart from `analysis_index` and, after a later published
    drop, its two exclusion columns. An id the bundle held before, or holds by
    any other row, frees nothing.
    """
    try:
        header, body = _read_table(b.analyses_path)
    except (IncrementError, OSError):
        return frozenset()
    held: dict[str, list[dict[str, str]]] = {}
    for values in body:
        held.setdefault(dict(zip(header, values)).get("analysis_id", ""), []).append(dict(zip(header, values)))
    published = [inc for inc in increments if inc.status == "published"]
    try:
        rescaled = rescaled_since(b, increments)
    except IncrementError:
        rescaled = {}  # the contract reports it; nothing is freed by a guess
    freed: set[str] = set()
    for later in (inc for inc in published if inc.number > number and not inc.declares_correction):
        try:
            rows = {r.get("analysis_id", ""): r for r in later.rows()[1]} if later.adds_rows else {}
        except IncrementError:
            continue
        for analysis_id in carried & rows.keys():
            found = held.get(analysis_id) or []
            dropped = any(analysis_id in inc.drop_ids for inc in published if inc.number > later.number)
            ignored = {"analysis_index", *(("exclude_from_build", "inclusion_reason") if dropped else ())}
            expected = _as_folded(rows[analysis_id], rescaled.get(later.number, {}))
            if len(found) == 1 and all(found[0].get(k) == v for k, v in expected.items() if k not in ignored):
                freed.add(analysis_id)
    return frozenset(freed)


def _safe_ids(inc: Increment) -> list[str]:
    try:
        return [r.get("analysis_id", "") for r in inc.rows()[1]]
    except IncrementError:
        return []


# ---------------------------------------------------------------------------
# What a Dense Store's splice says of the rows its fixed axis could not take


def increment_rows(report: Mapping[str, Any], lineage: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each added Analysis's rows read, and dropped for having no row on the Store's axis, from a Dense splice.

    The staged Store's `lineage` entry publishes them for good, so it is what is read, and the
    splice's `report` must say the same. Refused unless it counts each Analysis the splice added,
    once and in its order: a trait's lost variants are never left out of the record.
    """
    rows = lineage.get(INCREMENT_ROWS_KEY)
    added = report.get("added")
    if not isinstance(rows, list) or not all(
        isinstance(r, Mapping) and type(r.get("rows_read")) is int and type(r.get("off_axis")) is int
        and 0 <= r["off_axis"] <= r["rows_read"] for r in rows
    ) or [r.get("analysis_id") for r in rows] != added:
        raise IncrementError(
            f"the staged Store's lineage `{INCREMENT_ROWS_KEY}` does not count, for each Analysis the splice added, "
            "the rows its source gave and those with no row on the Store's Variant Axis (opengwasdb ADR 0125 §2)"
        )
    if report.get(INCREMENT_ROWS_KEY) != rows:
        raise IncrementError(f"the splice report's `{INCREMENT_ROWS_KEY}` are not the staged Store's")
    return [{key: r[key] for key in ("analysis_id", "rows_read", "off_axis")} for r in rows]


def axis_note(rows: Sequence[Mapping[str, Any]]) -> str:
    """The release note on what the added Analyses lost to the Store's fixed Variant Axis (`increment_rows`)."""
    read, lost = (sum(r[key] for r in rows) for key in ("rows_read", "off_axis"))
    worst = max(rows, key=lambda r: r["off_axis"] / max(r["rows_read"], 1))
    return (
        f"{len(rows):,} Analyses joined on the Store's own Variant Axis, which does not change. A source row whose "
        f"variant has no row there was dropped: {lost:,} of {read:,} source rows ({lost / max(read, 1):.2%}). "
        f"{worst['analysis_id']} lost the largest share, {worst['off_axis']:,} of {worst['rows_read']:,} "
        f"({worst['off_axis'] / max(worst['rows_read'], 1):.2%}). `{INCREMENT_ROWS_KEY}` counts each Analysis's."
    )


# ---------------------------------------------------------------------------
# The fold


def _replace_fields(line: str, header: Sequence[str], values: Mapping[str, str]) -> str:
    fields = line.split("\t")
    for column, value in values.items():
        fields[header.index(column)] = value
    return "\t".join(fields)


def fold(b: Bundle, number: int) -> dict[str, str]:
    """The bundle files increment `number` folds into, by path relative to the bundle (ADR 0045 §2).

    Pure: nothing is written. ``analyses.tsv`` gains the increment's rows,
    with ``analysis_index`` continuing the bundle's, and each declared drop's
    ``exclude_from_build`` and ``inclusion_reason`` are set. Each sidecar the
    increment carries gains its rows; ``quality_checks.tsv`` sets each drop's
    exclusion columns and ``exclusions.tsv`` gains each drop's row. Every other
    byte is kept. Raises `IncrementError` for what cannot fold.

    An increment with a `corrections` key refuses, whatever its value: only
    `ogstores.correction.rehearse` folds a correction, after validating it.
    """
    inc = _ordinary(b, number)
    texts = _fold(b, inc, frozenset(inc.replaced_ids), readmitted=frozenset(inc.readmitted_ids))
    rebound, _removed, _change = _fold_not_imputed(b, inc)
    return texts | rebound


def fold_removals(b: Bundle, number: int) -> tuple[str, ...]:
    """The bundle files increment `number`'s fold removes, by path relative to the bundle (#618).

    Pure, like :func:`fold`, and only ever ``bundle.NOT_IMPUTED_SIDECAR``: an
    accepted drop of the last Analysis the bundle's not-imputed table names
    leaves no table, so the fold removes it and its build.yaml binding
    (:func:`fold` rewrites build.yaml). Empty for every other increment.
    """
    return _fold_not_imputed(b, _ordinary(b, number))[1]


def not_imputed_change(b: Bundle, number: int) -> dict[str, Any] | None:
    """How increment `number`'s fold changes the bundle's generated not-imputed declaration, or None (#618).

    Pure, like :func:`fold`. ``sha256_before`` is the binding the fold replaces,
    ``removed`` the named Analyses its drops take out of the table, in the
    table's order, and ``sha256_after`` the binding it leaves: ``None`` when
    the last name goes, with the table and its binding. None when the fold
    changes neither file. Increment publication records it in the same
    transaction as the fold (``published.not_imputed`` and the register
    record's `increments` entry); it is the evidence through which a later
    plan is compared with the original completion record (`amendment`).
    """
    return _fold_not_imputed(b, _ordinary(b, number))[2]


def not_imputed_evidence_errors(value: Any, drop_ids: Sequence[str]) -> list[str]:
    """Why `value` is not a publication's not-imputed evidence for an increment dropping `drop_ids` (#618)."""
    fields = set(NOT_IMPUTED_EVIDENCE_FIELDS)
    if not isinstance(value, Mapping) or set(value) not in (fields, fields | {NOT_IMPUTED_ADDED_FIELD}):
        return [f"must be a mapping of exactly {', '.join(NOT_IMPUTED_EVIDENCE_FIELDS)}, and `added` where the "
                f"Increment's own decisions added names, not {value!r}"]
    errors: list[str] = []
    before, removed, after = (value[key] for key in NOT_IMPUTED_EVIDENCE_FIELDS)
    added = value.get(NOT_IMPUTED_ADDED_FIELD)
    if added is not None and not (
        isinstance(added, list) and added and all(isinstance(a, str) and a for a in added) and len(set(added)) == len(added)
    ):
        errors.append(f"`added` {added!r} is not a non-empty list of distinct analysis ids")
    if not _is_sha256(before) and not (before is None and added):
        errors.append(f"`sha256_before` {before!r} is not a sha256")
    if after is not None and not _is_sha256(after):
        errors.append(f"`sha256_after` {after!r} is neither a sha256 nor null")
    elif after == before:
        errors.append("`sha256_after` is `sha256_before`: a fold that changes no declaration records none")
    if (
        not isinstance(removed, list) or (not removed and not added)
        or not all(isinstance(a, str) and a for a in removed) or len(set(removed)) != len(removed)
    ):
        errors.append(f"`removed` {removed!r} is not a non-empty list of distinct analysis ids")
    elif undeclared := [a for a in removed if a not in drop_ids]:
        errors.append(f"`removed` names {', '.join(undeclared)}, which the increment does not drop")
    return errors


def _ordinary(b: Bundle, number: int) -> Increment:
    """Increment `number`, refused if it declares a correction: only `correction.rehearse` folds one."""
    inc = get(b, number)
    if inc.declares_correction:
        raise IncrementError(
            f"increment {directory_name(number)} declares a correction (`{CORRECTIONS_KEY}`); no route applies "
            "one yet (ADR 0045, 17 December amendment; #626), so it may only be rehearsed in memory"
        )
    return inc


def _fold_not_imputed(
    b: Bundle, inc: Increment,
) -> tuple[dict[str, str], tuple[str, ...], dict[str, Any] | None]:
    """The not-imputed table and build.yaml an ordinary increment's drops fold into, what they remove, and how (#618).

    The bundle's table names Analyses its completion leaves Observed-Only, and
    the folded release builds a dropped Analysis no more (it stays an excluded
    audit row). So a drop of a named Analysis takes its entry out of the
    active table, rebound in build.yaml; the last entry's drop takes the table
    and its binding. The table is held to its binding first. A drop of no named
    Analysis, and a bundle that declares no table, change neither file. The
    third value is :func:`not_imputed_change`'s evidence of the change.
    """
    dropped = {str(drop.get("analysis_id")) for drop in inc.drops}
    own = own_not_imputed(inc)
    declared = bundle_module.declares_not_imputed(b)
    if not own and (not dropped or not declared):
        return {}, (), None
    where = f"increment {directory_name(inc.number)}"
    try:
        named = (bundle_module.bound_not_imputed(b) or {}) if declared else {}
    except ValueError as exc:
        raise IncrementError(f"{where} cannot fold {bundle_module.NOT_IMPUTED_SIDECAR}: {exc}") from exc
    # A replacement's or re-admission's own decision replaces the bundle's for that Analysis.
    kept = {analysis_id: reason for analysis_id, reason in named.items()
            if analysis_id not in dropped and analysis_id not in own}
    kept |= own
    if kept == named:
        return {}, (), None
    data = bundle_module.render_not_imputed(kept) if kept else None
    before = str(bundle_module.not_imputed_binding(b.build)) if declared else None
    after = hashlib.sha256(data).hexdigest() if data is not None else None
    if before is None:
        recipe = _add_not_imputed_binding(b.root / "build.yaml", str(after), where)
    else:
        recipe = _rebind_not_imputed(b.root / "build.yaml", before, after, where)
    change: dict[str, Any] = {"sha256_before": before, "removed": [a for a in named if a in dropped],
                              "sha256_after": after}
    if added := [a for a in own if named.get(a) != own[a]]:
        change[NOT_IMPUTED_ADDED_FIELD] = added
    if data is None:
        return {"build.yaml": recipe}, (bundle_module.NOT_IMPUTED_SIDECAR,), change
    return {"build.yaml": recipe, bundle_module.NOT_IMPUTED_SIDECAR: data.decode("utf-8")}, (), change


def _add_not_imputed_binding(path: Path, new: str, where: str) -> str:
    """build.yaml's text with a ``not_imputed`` binding to `new` appended; every other byte kept."""
    text = path.read_text(encoding="utf-8")
    result = text + ("" if text.endswith("\n") or not text else "\n") + \
        f"{bundle_module.NOT_IMPUTED_KEY}:\n  sha256: {new}\n"
    before = yaml.safe_load(text) or {}
    if bundle_module.NOT_IMPUTED_KEY in before or yaml.safe_load(result) != {
        **before, bundle_module.NOT_IMPUTED_KEY: {"sha256": new}
    }:
        raise IncrementError(f"{where} cannot bind build.yaml's {bundle_module.NOT_IMPUTED_KEY} to its new table")
    return result


def _rebind_not_imputed(path: Path, old: str, new: str | None, where: str) -> str:
    """build.yaml's text with its ``not_imputed`` binding set to `new`, or removed; every other byte kept (#618).

    The binding is the two lines Manifest Generation writes (``not_imputed:``
    and an indented ``sha256: <old>``), edited in place, so a reviewed
    recipe's comments and order are not re-rendered. Anything else refuses,
    and the result must read as the old recipe with only that binding changed.
    """
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    key = f"{bundle_module.NOT_IMPUTED_KEY}:"
    at = [i for i, line in enumerate(lines) if line.rstrip("\r\n").rstrip() == key]
    values = {f"sha256: {old}", f"sha256: '{old}'", f'sha256: "{old}"'}
    if (
        len(at) != 1 or at[0] + 1 >= len(lines) or lines[at[0] + 1].strip() not in values
        or not lines[at[0] + 1][:1].isspace()
        or (at[0] + 2 < len(lines) and lines[at[0] + 2][:1].isspace() and lines[at[0] + 2].strip())
    ):
        raise IncrementError(
            f"{where} cannot rebind build.yaml's {bundle_module.NOT_IMPUTED_KEY}: it is not the two-line "
            f"binding of sha256 {old} the generator writes"
        )
    i = at[0]
    if new is None:
        del lines[i:i + 2]
    else:
        indent = lines[i + 1][: len(lines[i + 1]) - len(lines[i + 1].lstrip())]
        ending = lines[i + 1][len(lines[i + 1].rstrip("\r\n")):]
        plain = yaml.safe_load(f"sha256: {new}") == {"sha256": new}
        lines[i + 1] = f"{indent}sha256: {new if plain else repr(new)}{ending}"
    result = "".join(lines)
    before = yaml.safe_load(text)
    expected = {k: v for k, v in before.items() if k != bundle_module.NOT_IMPUTED_KEY}
    if new is not None:
        expected[bundle_module.NOT_IMPUTED_KEY] = {"sha256": new}
    if yaml.safe_load(result) != expected:
        raise IncrementError(f"{where} cannot rebind build.yaml's {bundle_module.NOT_IMPUTED_KEY} in place")
    return result


def _fold(b: Bundle, inc: Increment, replaced: frozenset[str],
          readmitted: frozenset[str] = frozenset()) -> dict[str, str]:
    """`fold`'s one implementation, for an ordinary increment and `ogstores.correction.rehearse` alike.

    `replaced` names admitted Analyses (a declared replacement, or a validated
    correction) and `readmitted` excluded audit rows (ADR 0046 §8). Each one's
    bundle row and per-Analysis sidecar rows are swapped for the increment's,
    which follow the kept rows in the splice's order (ADR 0112 §2: a replace is
    a drop and an add), and every row's ``analysis_index`` is renumbered. No
    removal exclusion is written for it. A replacement takes its own row in
    every sidecar that held one; a re-admission's old exclusion rows go, so its
    excluded reason is never left beside its admitted row. The old rows stay in
    the increment's ``superseded/``.
    """
    number = inc.number
    texts: dict[str, str] = {}

    lines = _lines(b.analyses_path)
    header = lines[0].split("\t")
    added = _lines(inc.analyses_path) if inc.adds_rows else []
    brought = first_use_columns(added[0].split("\t"), header) if added else None
    if brought:
        # The columns' first use: every row the bundle already holds takes each one's default.
        defaults = "\t".join(FIRST_USE_ROW_COLUMNS[c] for c in brought)
        lines = ["\t".join([lines[0], *brought]), *(f"{line}\t{defaults}" for line in lines[1:])]
        header = [*header, *brought]
    if "analysis_id" not in header:
        raise IncrementError(f"{b.analyses_path} has no 'analysis_id' column, so it cannot fold")
    unexcluded = [c for c in EXCLUSION_COLUMNS if c not in header] if inc.drops else []
    if unexcluded:
        # The bundle's first exclusion: every other row, the increment's included, is blank there.
        header = [*header, *unexcluded]
        lines, added = (
            [f"{table[0]}\t" + "\t".join(unexcluded), *(line + "\t" * len(unexcluded) for line in table[1:])]
            if table else table for table in (lines, added)
        )
    id_at = header.index("analysis_id")
    rows_by_id = {line.split("\t")[id_at]: i for i, line in enumerate(lines[1:], 1)}
    admitted = {
        a for a, i in rows_by_id.items()
        if not _excluded(dict(zip(header, lines[i].split("\t"))), i - 1)
    }
    for drop in inc.drops:
        analysis_id = str(drop.get("analysis_id"))
        if analysis_id not in admitted:
            raise IncrementError(f"increment {directory_name(number)} drops {analysis_id!r}, not an admitted Analysis")
        at = rows_by_id[analysis_id]
        lines[at] = _replace_fields(lines[at], header, {
            "exclude_from_build": "true",
            "inclusion_reason": removed_reason(number, str(drop.get("reason"))),
        })
    for analysis_id in replaced:
        if analysis_id not in admitted:
            raise IncrementError(
                f"increment {directory_name(number)} replaces {analysis_id!r}, not an admitted Analysis: "
                "a correction never re-admits"
            )
    for analysis_id in readmitted:
        if analysis_id not in rows_by_id or analysis_id in admitted:
            raise IncrementError(
                f"increment {directory_name(number)} re-admits {analysis_id!r}, not an excluded audit row of the bundle"
            )
    gone = replaced | readmitted
    if gone:
        lines = [lines[0], *(line for line in lines[1:] if line.split("\t")[id_at] not in gone)]
    if inc.adds_rows:
        if added[0].split("\t") != header:
            raise IncrementError(f"increment {directory_name(number)}'s columns are not the bundle's")
        missing = sorted(gone - {line.split("\t")[id_at] for line in added[1:]})
        if missing:
            raise IncrementError(f"increment {directory_name(number)} replaces {missing} without their rows")
        next_index = len(lines) - 1
        for offset, line in enumerate(added[1:]):
            if "analysis_index" in header:
                line = _replace_fields(line, header, {"analysis_index": str(next_index + offset)})
            lines.append(line)
    elif gone:
        raise IncrementError(f"increment {directory_name(number)} replaces {sorted(gone)} without their rows")
    if gone and "analysis_index" in header:
        lines[1:] = [_replace_fields(line, header, {"analysis_index": str(i)}) for i, line in enumerate(lines[1:])]
    texts[ANALYSES_FILE] = "\n".join(lines) + "\n"

    drop_rows = {str(d.get("analysis_id")): d for d in inc.drops}
    sidecar_names = set(_sidecar_paths(inc.root))
    for relative in (bundle_module.QUALITY_CHECKS_SIDECAR, bundle_module.EXCLUSIONS_SIDECAR):
        if drop_rows and record_files.stored(b.root / relative).is_file():
            sidecar_names.add(Path(relative).name)
    if replaced:
        for name, path in _sidecar_paths(b.root).items():
            if name in sidecar_names or name in CREATED_BY_FOLD:
                continue
            held = sorted(replaced & set(_sidecar_ids(path)))
            if held:
                raise IncrementError(
                    f"increment {directory_name(number)} replaces {held} but carries no "
                    f"{SIDECARS_DIRNAME}/{name}: a replacement takes its own sidecar rows"
                )
    if readmitted:
        for name, path in _sidecar_paths(b.root).items():
            if name not in sidecar_names and readmitted & set(_sidecar_ids(path)):
                sidecar_names.add(name)
    for created in CREATED_BY_FOLD:
        recorded = _sidecar_paths(b.root).get(created)
        if replaced and recorded is not None and replaced & set(_sidecar_ids(recorded)):
            sidecar_names.add(created)  # a replaced row's record goes, unless the increment carries one
    analyses_header = header
    analyses_lines = _lines(b.analyses_path)
    for name in sorted(sidecar_names):
        relative = f"{SIDECARS_DIRNAME}/{name}"
        path, own = record_files.stored(b.root / relative), record_files.stored(inc.root / relative)
        if name in CREATED_BY_FOLD and not path.is_file():
            side = ["\t".join(CREATED_BY_FOLD[name])]  # its first use: the fold creates it
        elif not path.is_file():
            raise IncrementError(f"increment {directory_name(number)}'s {relative} has no counterpart in the bundle")
        else:
            side = _lines(path)
        side_header = side[0].split("\t")
        if relative == bundle_module.QUALITY_CHECKS_SIDECAR and drop_rows:
            id_col = side_header.index("analysis_id")
            for i, line in enumerate(side[1:], 1):
                analysis_id = line.split("\t")[id_col]
                if analysis_id in drop_rows:
                    side[i] = _replace_fields(line, side_header, {
                        "exclude_from_build": "true", "exclusion_reason": removal_code(number),
                    })
        if replaced and "analysis_id" in side_header and name not in CREATED_BY_FOLD:
            id_col = side_header.index("analysis_id")
            held = replaced & {line.split("\t")[id_col] for line in side[1:]}
            carried = set(_sidecar_ids(own)) if own.is_file() else set()
            if held - carried:
                raise IncrementError(
                    f"increment {directory_name(number)}'s {relative} has no row for replaced "
                    f"{sorted(held - carried)}: a replacement takes its own sidecar rows"
                )
        if gone and "analysis_id" in side_header:
            id_col = side_header.index("analysis_id")
            side = [side[0], *(line for line in side[1:] if line.split("\t")[id_col] not in gone)]
        if own.is_file():
            extra = _lines(own)
            if extra[0].split("\t") != side_header:
                raise IncrementError(f"increment {directory_name(number)}'s {relative} header is not the bundle's")
            side.extend(extra[1:])
        if relative == bundle_module.EXCLUSIONS_SIDECAR:
            for analysis_id, drop in drop_rows.items():
                source = dict(zip(analyses_header, analyses_lines[rows_by_id[analysis_id]].split("\t")))
                values = {
                    "analysis_id": analysis_id,
                    "source_analysis_id": source.get("source_analysis_id", analysis_id),
                    "category": "increment_drop",
                    "reason": removal_code(number),
                    "detail": str(drop.get("reason")),
                    "exclude_from_build": "true",
                }
                side.append("\t".join(values.get(column, "") for column in side_header))
        texts[relative] = "\n".join(side) + "\n"
    return texts


def _sidecar_paths(root: Path) -> dict[str, Path]:
    """The sidecars under `root` a fold carries, by name: every `sidecars/*.tsv`, plain or zipped, but the increment-local ones."""
    directory = root / SIDECARS_DIRNAME
    if not directory.is_dir():
        return {}
    found = {record_files.plain(p).name for p in directory.iterdir()}
    return {
        name: record_files.stored(directory / name) for name in sorted(found)
        if name.endswith(".tsv") and name not in INCREMENT_LOCAL_SIDECARS
    }


def _sidecar_ids(path: Path) -> list[str]:
    header, body = _read_table(path)
    if "analysis_id" not in header:
        return []
    at = header.index("analysis_id")
    return [r[at] for r in body]


__all__ = [
    "MOVED_FILTERS_KEY",
    "admitted_later",
    "ACCEPTANCE_KEYS",
    "CORRECTIONS_KEY",
    "READMISSIONS_KEY",
    "named_in_text",
    "REPLACEMENTS_KEY",
    "SUPERSEDED_DIRNAME",
    "INCREMENTS_DIRNAME",
    "INCREMENT_FILE",
    "Increment",
    "IncrementError",
    "NOT_IMPUTED_EVIDENCE_FIELDS",
    "NOT_IMPUTED_EVIDENCE_KEY",
    "PUBLISHED_KEYS",
    "SOURCE_RECORD_FILE",
    "SOURCE_RECORD_KEYS",
    "SEVERAL_SOURCE_STORES",
    "STATUSES",
    "axis_note",
    "check",
    "content_sha256",
    "correction_placements",
    "declaration_sha256",
    "directory_name",
    "eligibility_errors",
    "fold",
    "fold_removals",
    "get",
    "increment_rows",
    "load",
    "not_imputed_change",
    "not_imputed_evidence_errors",
    "open_increment",
    "removal_code",
    "removed_reason",
    "row_publications",
    "scan",
    "superseded",
    "transition_errors",
    "validate_transition",
]
