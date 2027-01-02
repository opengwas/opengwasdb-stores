"""The shared Manifest Generation pipeline: frozen Source Inventory -> candidate Release Bundle.

The pipeline every Source Collection uses (ADR 0036), first written for the
GWAS Catalog (issue #153) and generalised onto any release config by #287. It
is the registry-owned orchestration between a frozen Source Inventory, with
its connector files frozen beside it (#283), and a candidate Release Bundle.
It owns five things and nothing else:

- **reading the release config** (``manifest_generation.release_config``) and
  the reviewed per-Analysis listings it names;
- **deriving the canonical resolver manifest** from the frozen inventory's exact
  ``data_file`` paths and the release's per-study-design method tiers, with
  the per-Analysis metadata of the frozen Source Metadata Table;
- **invoking the upstream resolver subprocess** and recording the argv that
  actually ran. The reference panel, the worker pool and per-Analysis
  checkpointing are owned by ``opengwasdb resolve-analyses`` (opengwasdb#208);
  this module never loads a reference, forks a worker, or computes an ancestry,
  allele alignment, or phenotype SD itself;
- **accounting for every record** before anything is written: exactly one record
  per selected Analysis, no missing/stale/duplicate records, and every
  record's source identity and method tier matching the manifest that was
  resolved. Records are kept once per Source Collection and reused by every
  Selection (#284, ``manifest_generation.resolution_area``); the resolution
  receipt names exactly the kept records a candidate is decided from;
- **applying the registry's release membership and exclusion policy** -- the
  decisions in ADR 0025 (``exclude_from_build`` audit rows), issue #152
  (full-reference ancestry assignment; source-AF-only quantitative estimation;
  non-target/unassigned/orientation/SD-unavailable/resolution failures become
  controlled, explained exclusions), the Quality Checks (#285), and the pinned
  OpenGWASDB Analysis schema.

Output is a **candidate-only** Release Bundle, rendered deterministically and
emitted through the shared emitter (``manifest_generation.emit``, #248). It
never builds, validates or materialises a Store, never redownloads or copies a
source body, never invokes Store Release Build, and never infers an accepted
status.

Where a value is the statistics (ancestry fit, allele alignment, phenotype-SD
estimate) it comes from the resolver record; where a value is a release decision
(membership, method tier, exclusion) it is made here. That line is ADR 0012 /
ADR 0017's, not this module's invention.

See ``docs/spec/store-release-workflow.md`` (Manifest Generation) and
``docs/spec/release-config.md``; the operator entry point is
``manifest_generation.generate_candidate``.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Mapping, Sequence

import yaml

from ogstores import bundle as bundle_module
from ogstores import besd_sources, engine
from ogstores import licences
from ogstores import record_files
from ogstores.bundle import (
    ASSOCIATION_COVERAGES,
    NOT_IMPUTED_KEY,
    NOT_IMPUTED_SIDECAR,
    read_not_imputed_table,
    read_sidecar_text,
    SUPERPOPULATIONS,
    ColumnMapBinding,
    is_valid_column_map_file,
    not_imputed_unbuilt,
    render_not_imputed,
)
from ogstores.increment import FIRST_USE_ROW_COLUMNS
from manifest_generation import resolution_agreement as agreement
from manifest_generation import REPO_ROOT, panel_frequency, quality_checks
from manifest_generation.completion import (
    CompletionRecipe,
    acceptance as completion_acceptance,
    blocked_reason,
    completion_block,
)
from manifest_generation.quality_checks import (
    NON_QUANTITATIVE_EFFECT_SCALES,
    CheckSummary,
    Stage,
    diagnostic_count,
    record_section,
)
from manifest_generation.ancestry_sidecar import format_sidecar_float
from manifest_generation.generation_rules import INFO_SCORE_KINDS
from manifest_generation.indexed_subsets import resolve_indexed_subsets
from manifest_generation.resolution_area import (
    KeptRecord,
    ResolutionArea,
    ResolutionAreaError,
)
from manifest_generation.acquisition_manifest import BESD_MEMBERS, AcquisitionManifest, Lineage
from manifest_generation.safe_write import atomic_write_bytes
from manifest_generation.source_inventory import (
    INVENTORY_COLUMNS,
    InventoryError,
    MethodTier,
    SourceInventoryRow,
    duplicate_content_groups,
)
from manifest_generation.p_value_tests import (
    DECLARED_STANDARDISED,
    EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS,
    AncestryAdmission,
    DirectionCheck,
    EffectScaleDecision,
    ScaleScreen,
    read_ancestry_admissions,
    read_direction_checks,
    read_scale_screen,
    ReviewedTableError,
    ReviewedValue,
    declared_p_value_test,
    read_effect_scale_decisions,
    read_hits_decisions,
    read_reviewed_exclusions,
    read_maf_threshold_overrides,
    read_case_count_overrides,
    read_p_value_tests,
    read_sample_size_overrides,
    SampleSizeOverride,
    read_sample_size_confirmations,
    SampleSizeConfirmation,
)
from manifest_generation.release_config import DeclaredResolver, ReleaseConfig, load_release_config
from manifest_generation.connector_tsv import FreezeError
from manifest_generation.freeze import (
    OriginalMissingError,
    load_collection_intent,
    load_frozen_connectors,
    load_provenance,
)
from manifest_generation.region_filtered_acquisition import frozen_evidence, frozen_pass_lineage, region_lineage_problems
from manifest_generation.trait_ontology_mapping import (
    MOLECULAR_COLUMNS,
    CanonicalTraitMappingTable,
    SourceTrait,
    TraitOntologyMapping,
    TraitOntologyMappingError,
    TraitOntologyMappingRun,
    map_trait_ontologies,
)

# ---------------------------------------------------------------------------
# Contract constants
# ---------------------------------------------------------------------------

#: The only Release Status a Phase B candidate workflow may write.
CANDIDATE_STATUS: str = "candidate"

#: ``opengwasdb resolve-analyses`` columns this module writes, in file order.
#: The resolver reads these names (or their documented aliases); the checksum is
#: emitted canonically as ``checksum``.
RESOLVER_MANIFEST_COLUMNS: tuple[str, ...] = (
    "analysis_id",
    "source_file",
    "source_reader_capability",
    "stored_effect_scale",
    "original_sd_method",
    "sample_size",
    "checksum",
    "checksum_algorithm",
    "size_bytes",
    "source_genome_build",
    "info_score_threshold",
    "imputation_score_column",
    "imputation_score_kind",
    "imputation_score_provenance",
    "maf_threshold",
    "source_probe_id",
    "p_value_test",
)

#: The resolver manifest columns of a release with an Analysis whose frequencies are the LD
#: panel's (opengwasdb ADR 0123): its ``eaf_source`` and its publication's super-population,
#: which stands as its Assigned Ancestry. Absent from every other manifest.
PANEL_RESOLVER_COLUMNS: tuple[str, ...] = ("eaf_source", "assigned_ancestry")

#: The canonical Release Bundle ``analyses.tsv`` columns this generator emits.
#: Shared-core columns come from OpenGWASDB's Analysis schema (ADR 0017);
#: registry-only columns explain membership (ADR 0025).
ANALYSES_COLUMNS: tuple[str, ...] = (
    "analysis_index",
    "analysis_id",
    "source_analysis_id",
    "source_label",
    "analysis_label",
    "trait_ontology_label",
    "trait_ontology_id",
    "trait_ontology_mapping_method",
    "source_file",
    "source_reader_capability",
    "source_url",
    "source_bundle_id",
    "downloaded_file",
    "checksum",
    "checksum_algorithm",
    "size_bytes",
    "source_genome_build",
    "license",
    "publication_doi",
    "publication_pmid",
    "consortium",
    "first_author",
    "source_ancestry_label",
    "assigned_ancestry",
    "ancestry_assignment_method",
    "original_effect_scale",
    "original_sd",
    "original_sd_method",
    "stored_effect_scale",
    "sample_size_kind",
    "sample_size_scope",
    "sample_size",
    "n_cases",
    "n_controls",
    "analysis_group_id",
    "info_score_threshold",
    "imputation_score_column",
    "imputation_score_kind",
    "imputation_score_provenance",
    "maf_threshold",
    # The declared test its source's p-value comes from (opengwasdb ADR 0085).
    # A build reads it from the build manifest this table becomes, so
    # `joint_2df` skips the effect-consistency check (#510) and `mr_mega` refuses.
    "p_value_test",
    "inclusion_reason",
    "exclude_from_build",
)

#: The target annotation columns (#300): the target span as cis coordinates
#: and how the target was resolved. A release with no targeted Analysis omits
#: them entirely (docs/release-metadata-schema.md); in one that has some, an
#: Analysis with no target leaves them blank.
TARGET_ANALYSES_COLUMNS: tuple[str, ...] = (
    "trait_chr", "trait_bp", "mhc", "target_resolution_method", "n_target_rows",
)
#: The measured tissue and assay context, rendered when any Analysis has one.
CONTEXT_ANALYSES_COLUMNS: tuple[str, ...] = ("tissue", "context")
#: Whose allele frequencies an Analysis holds (opengwasdb ADR 0123): `reference_panel` for a
#: source the LD panel's were filled into (#640), blank for the study's own. Rendered when any
#: Analysis has the panel's, last, so a bundle that predates it gains it at its end.
EAF_SOURCE_COLUMN = "eaf_source"
#: Where those columns go after ``ANALYSES_COLUMNS``, when present: OGS-00007's order.
OPTIONAL_ANALYSES_COLUMNS: tuple[str, ...] = (
    "trait_chr", "trait_bp", "tissue", "context", "mhc", "target_resolution_method", "n_target_rows",
    "sample_size_column_exclusion_reason", EAF_SOURCE_COLUMN,
)

#: ``sidecars/analysis_targets.tsv`` (#300): every targeted Analysis's target
#: annotation from the Source Metadata Table. Absent when no Analysis has one.
ANALYSIS_TARGETS_COLUMNS: tuple[str, ...] = (
    "analysis_id",
    "target_assay_id",
    "target_symbol",
    "target_ensembl_gene_id",
    "target_chromosome",
    "target_start",
    "target_end",
    "target_mhc",
    "target_is_aggregate",
    "target_resolution_method",
    "target_rows",
)

#: ``sidecars/source_readiness.tsv``: the frozen inventory's 14 columns plus the
#: two derived columns that make it a membership audit rather than a copy.
SOURCE_READINESS_COLUMNS: tuple[str, ...] = INVENTORY_COLUMNS + (
    "duplicate_content_group",
    "candidate_membership",
)

#: ``sidecars/reference_overlap.tsv`` (issue #174). The ``rows_scanned`` /
#: ``variant_reference_rows_matched`` / ``variant_reference_rate`` columns are
#: the legacy pre-INFO counts kept for older records; the
#: ``build_eligible_*`` columns are the post-INFO denominator this gate uses
#: whenever a record carries it.
REFERENCE_OVERLAP_COLUMNS: tuple[str, ...] = (
    "analysis_id", "ancestry_reference_id", "ancestry_rows_scanned",
    "ancestry_rows_matched", "ancestry_reference_rate", "variant_reference",
    "rows_scanned", "variant_reference_rows_matched", "variant_reference_rate",
    "build_eligible_rows", "build_eligible_rows_on_variant_reference",
    "build_eligible_rows_off_variant_reference", "build_eligible_rate",
    "stop_reason", "exclude_from_build",
)

ANCESTRY_SIDECAR_COLUMNS: tuple[str, ...] = (
    "analysis_id",
    "source_analysis_id",
    "source_ancestry_label",
    "assigned_ancestry",
    "ancestry_assignment_method",
    "ancestry_reference_id",
    "af_overlap",
    "dominant_superpop",
    "dominant_proportion",
    "runner_up_margin",
    "nnls_residual",
    "gate_reason",
    "eaf_orientation",
    "eaf_orientation_r",
    "source_assigned_mismatch",
    "ancestry_notes",
) + tuple(f"ancestry_prop_{superpop}" for superpop in SUPERPOPULATIONS)

SD_ESTIMATION_SIDECAR_COLUMNS: tuple[str, ...] = (
    "analysis_id",
    "source_analysis_id",
    "status",
    "skip_reason",
    "af_source",
    "ancestry_reference_id",
    "original_sd",
    "original_sd_method",
    "n_variants_considered",
    "n_variants_overlapping",
    "n_variants_excluded_ambiguous",
    "n_variants_excluded_mismatch",
    "n_variants_excluded_missing_af",
    "n_variants_excluded_maf",
    "n_variants_retained",
    "maf_min",
    "maf_max",
    "implied_sd_median",
    "sd_dispersion",
    "estimator_version",
    "sd_notes",
)

# Issue #174: stop before a Hybrid build projects OGS-00011-scale overflow;
# <5% matched rows signals a likely source-specific assembly/allele mismatch.
MAX_OFF_REFERENCE_SHARE = 0.25
LOW_OVERLAP_RATE = 0.05

#: The two resolver values that mean a declared score was actually evaluated:
#: `disabled` is an explicit zero floor, `filtered` a positive one. A declared
#: Analysis whose record reports anything else has no usable score evidence.
USABLE_INFO_SCORE_STATES: frozenset[str] = frozenset({"disabled", "filtered"})

#: The two resolver ``maf_state`` values that mean the threshold was actually
#: applied: `disabled` is an explicit zero floor, `filtered` a positive one. Any
#: other value (including the ``unavailable`` of an absent request) is no MAF
#: evidence, so ``analyses.tsv`` emits literal ``NaN``.
USABLE_MAF_STATES: frozenset[str] = frozenset({"disabled", "filtered"})

EXCLUSION_COLUMNS: tuple[str, ...] = (
    "analysis_id",
    "source_analysis_id",
    "study_design",
    "category",
    "reason",
    "detail",
    "resolver_status",
    "exclude_from_build",
)

#: Exclusion reasons that are release policy rather than a Quality Check (#285),
#: with their sidecar ``category``: a missing or failed Resolution Record has
#: nothing to measure, missing counts are Source Metadata Table facts, and the
#: Store Composition Rule is a release-level admission rule (ADR 0033). Every
#: other reason is declared by a Quality Check (``quality_checks``).
POLICY_EXCLUSION_CATEGORIES: Mapping[str, str] = {
    "resolution_failed": "resolution",
    # The resolver measured the stored z against the source's own p-value and
    # refused it (opengwasdb#510, ADR 0069): a fact about the source's effect
    # column, kept apart from a parse failure so a reviewer can exclude by it.
    "effect_consistency_refused": "resolution",
    "missing_sample_size": "metadata",
    "missing_case_control_counts": "metadata",
    "not_maf_filtered": "store_composition",
    # The record's Top Hits by beta/SE and by P disagree (opengwasdb ADR 0124), and no
    # release_policy.hits_decisions row says a reviewer read the paper (#643).
    "hits_disagree_unreviewed": "resolution",
    # Resolved afresh by a build that records Top Hits, without them: not measured is never a
    # pass (#643).
    "hits_not_measured": "resolution",
    # The owner ordered it out (release_policy.reviewed_exclusions, #643): a paper review's
    # removal, or a joint test, whose record cannot be trusted to hold it back.
    "reviewed_exclusion": "review",
    # Its Source Ancestry Label is mixed or names another ancestry, and no
    # release_policy.ancestry_admissions row admits the file (ADR 0046 §5, #647).
    "ancestry_label_unreviewed": "ancestry",
}


def controlled_exclusion_categories() -> dict[str, str]:
    """The controlled exclusion vocabulary (#152), each reason with its category.

    Every excluded ready Analysis carries exactly one of these, so "why is this
    Analysis absent" has one spelling: the release policy's own reasons and
    those of every registered Quality Check.
    """
    return {**POLICY_EXCLUSION_CATEGORIES, **quality_checks.exclusion_categories()}


#: Resolver record statuses that this module treats as a completed resolution.
_RESOLVER_RECORD_STATUSES: tuple[str, ...] = ("success", "controlled_failure")

#: The resolver record/index schema this registry can finalise. A record or index
#: declaring a different version is incompatible and must fail rather than be
#: interpreted field-by-field against a schema it was not written for.
SUPPORTED_RECORD_SCHEMA_VERSION: int = 1

#: The resolution-receipt schema this module writes and reads. Version 2 (#284)
#: names each Analysis's kept Resolution Record in the Source Collection's
#: resolution area -- fingerprint digest, record checksum and path.
RECEIPT_SCHEMA_VERSION: int = 2

#: Every key a resolution receipt carries. A receipt with any other key is
#: refused; a later release-policy key (#285) is added here explicitly.
RECEIPT_KEYS: frozenset[str] = frozenset(
    {
        "receipt_schema_version",
        "record_schema_version",
        "manifest_sha256",
        "analysis_ids",
        "resolver",
        "contract",
        "resolution_area",
        "records",
    }
)

#: Receipt versions written before #284, whose records lived in the Store
#: Release's Work Root (``resolver/records/``). Receipts of emitted candidates
#: (``source_snapshot.resolver_receipt`` in their ``release.yaml``) remain their
#: provenance; reading one again is refused by name rather than as corrupt.
HISTORICAL_RECEIPT_SCHEMA_VERSIONS: tuple[int, ...] = (1,)

#: ``_verify_fingerprints``' ``column_map`` when the caller has no binding to compare.
_NOT_CHECKED: object = object()

#: Filename of the registry-side resolution receipt in the run's Work Root.
RECEIPT_FILENAME: str = "resolution_receipt.json"


#: The upstream resolver this module invokes; overridable only for tests through
#: ``--resolver`` so production always uses the pinned ``opengwasdb`` CLI.
DEFAULT_RESOLVER_BIN: str = "opengwasdb"
RESOLVER_SUBCOMMAND: str = "resolve-analyses"


class CandidateError(ValueError):
    """A candidate could not be derived, resolved, verified or finalised safely."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateConfiguration:
    """A release config reduced to the facts candidate generation needs (#287).

    ``base`` is the loaded release config (``manifest_generation.release_config``):
    the Source Collection and its frozen inventory, the Selection, method
    tiers, Reference Resources and runtime, which preflight reads too, so a
    candidate and its preflight cannot disagree about them. The fields here
    are the release identity, the Build Recipe shape and the release policy in
    the form this module applies them, with the reviewed listings read.
    """

    base: ReleaseConfig
    label: str
    access_posture: str
    trial: bool
    description: str
    notes: str
    #: The collection-wide Analytical Metadata defaults (``defaults``): an
    #: Analysis whose Source Metadata Table cell is blank takes the default.
    defaults: Mapping[str, Any]
    layout: str
    completion_state: str
    build_command: str
    build_options: Mapping[str, Any]
    post: Mapping[str, Any]
    #: ``maf_floor``, ``extraction_panel`` and ``gates``, as the resolver is passed them.
    ancestry_block: Mapping[str, Any]
    #: ``maf_min``, ``maf_max`` and ``dispersion_max``, where declared.
    effect_scale_block: Mapping[str, Any]
    reader_capability: str
    #: The super-population the Selection expects (``release_policy.selection_superpopulation``).
    target_ancestry: str
    info_score_threshold: str
    imputation_score_declarations: Path | None
    #: Requested per-Analysis MAF floor, canonical string, or ``None`` when
    #: ``defaults.maf_threshold`` is omitted (= no MAF filter at all).
    maf_threshold: str | None
    #: Genotyping technologies whose Analyses are exempt from the default MAF
    #: floor (``release_policy.maf_filter_exempt_genotyping_technologies``). An
    #: Analysis is exempt when it has non-empty technology metadata and every
    #: technology is in this list.
    maf_filter_exempt_genotyping_technologies: tuple[str, ...]
    #: The reviewed per-Analysis MAF-floor exemption file
    #: (``release_policy.maf_filter_exempt_analyses``), or ``None`` when the key
    #: is absent (= no Analysis is exempt).
    maf_filter_exempt_analyses_path: Path | None
    #: ``analysis_id -> recorded reason`` read from that file. An exempt
    #: Analysis emits literal ``NaN`` exactly as an exempt technology does, and
    #: the reason is carried into the resolution receipt.
    maf_filter_exempt_analyses: Mapping[str, str]
    #: The reviewed effect-placeholder exclusion file
    #: (``release_policy.effect_placeholder_exclusions``), or ``None`` when absent.
    effect_placeholder_exclusions_path: Path | None = None
    #: ``analysis_id -> recorded reason`` read from that file; each listed
    #: Analysis is excluded as ``effect_placeholder_rows``.
    effect_placeholder_exclusions: Mapping[str, str] = field(default_factory=dict)
    #: The reviewed sample-size-column exclusion file
    #: (``release_policy.sample_size_column_exclusions``, ADR 0117), or ``None``.
    sample_size_column_exclusions_path: Path | None = None
    #: ``analysis_id -> recorded reason``; each listed Analysis emits
    #: ``sample_size_column_exclusion_reason``, so a build stores no per-variant N for it.
    sample_size_column_exclusions: Mapping[str, str] = field(default_factory=dict)
    #: ``analysis_id -> reason`` from ``release_policy.not_imputed`` (#618): the
    #: Analyses a Hybrid completion leaves Observed-Only. Its own declaration, never
    #: derived from ``sample_size_column_exclusions``; carried as
    #: ``sidecars/not_imputed.json`` and bound in ``build.yaml``.
    not_imputed: Mapping[str, str] = field(default_factory=dict)
    #: ``release_policy.store_composition.require_maf_filtered`` (issue #203): a
    #: shared Store admits only Analyses whose rows were MAF-filtered, so an
    #: included Analysis with no applied MAF floor is excluded as
    #: ``not_maf_filtered``.
    require_maf_filtered: bool = False
    #: The ``indexed_subsets`` declarations to emit (stores #210). ``None`` means
    #: emit no key at all (a Ragged release); the default is the maintained
    #: ``hm3`` declaration for Dense and Hybrid releases.
    indexed_subsets: tuple[Mapping[str, Any], ...] | None = None
    #: The reviewed reason an operator deliberately omitted the default (`#210`).
    #: Recorded in release.yaml notes so the omission is reviewable.
    indexed_subsets_opt_out: str | None = None
    #: The release's Quality Check threshold overrides (``quality_checks:``,
    #: #285): check name -> parsed threshold. Empty means every check uses its
    #: shared default. Recorded in the resolution receipt and validation.yaml.
    quality_check_overrides: Mapping[str, Any] = field(default_factory=dict)
    #: ``release_policy.trust_source_ancestry_without_af`` (#287): an Analysis
    #: whose record shows no allele frequency takes the Source Metadata Table's
    #: super-population as Assigned Ancestry (``source_trusted_no_af``).
    trust_source_ancestry_without_af: bool = False
    #: ``release_policy.keep_unassigned_ancestry_as_warning`` (#290): an Analysis
    #: the ancestry gates left unassigned is kept, unassigned, as a warning.
    keep_unassigned_ancestry_as_warning: bool = False
    #: The Ancestry Reference Panel's declaration,
    #: ``resources/reference-resources/<id>/resource.yaml``: its ``genome_build``
    #: is the resolver's ``--reference-build`` (opengwasdb#277).
    ancestry_reference_declaration: Path | None = None
    #: The liftover chain's declaration, ``resources/reference-resources/<id>/resource.yaml``,
    #: when ``ancestry_assignment.liftover_chain_resource_id`` names one (#292).
    liftover_chain_declaration: Path | None = None
    #: The completion recipe the release config declares (#340, ADR 0037), or
    #: ``None`` for a release that completes nothing.
    completion: CompletionRecipe | None = None
    #: ``release_policy.p_value_tests`` and what it declares (opengwasdb#371):
    #: ``analysis_id -> (p_value_test, reason)``; see ``p_value_tests``.
    p_value_tests_path: Path | None = None
    p_value_tests: Mapping[str, ReviewedValue] = field(default_factory=dict)
    #: ``release_policy.maf_threshold_overrides`` and its rows (opengwasdb#371):
    #: ``analysis_id -> (maf_threshold, reason)``, each replacing the default floor.
    maf_threshold_overrides_path: Path | None = None
    maf_threshold_overrides: Mapping[str, ReviewedValue] = field(default_factory=dict)
    #: ``release_policy.case_count_overrides`` and its rows (opengwasdb#579):
    #: ``analysis_id -> (n_cases, reason)``. The value is the Analysis's emitted ``n_cases``
    #: in place of the study metadata's, and its ``sample_size`` is ``n_cases + n_controls``.
    case_count_overrides_path: Path | None = None
    case_count_overrides: Mapping[str, ReviewedValue] = field(default_factory=dict)
    #: ``release_policy.effect_scale_decisions`` and its rows (ADR 0046 §9, #643):
    #: ``analysis_id -> EffectScaleDecision``. A listed Analysis is built on the decision's
    #: scale, through the method tier that stores it, with the decision's counts, and only
    #: from a source whose Acquisition Manifest row carries the decision's repair.
    effect_scale_decisions_path: Path | None = None
    effect_scale_decisions: Mapping[str, EffectScaleDecision] = field(default_factory=dict)
    #: ``release_policy.hits_decisions`` and its rows (opengwasdb ADR 0124, #643):
    #: ``analysis_id -> (source, reason)``. A Resolution Record that says ``hits_disagree``
    #: holds its Analysis out unless it is listed here.
    hits_decisions_path: Path | None = None
    hits_decisions: Mapping[str, ReviewedValue] = field(default_factory=dict)
    #: ``release_policy.reviewed_exclusions`` and its rows (#643): ``analysis_id -> (source,
    #: reason)``. A listed Analysis is excluded as ``reviewed_exclusion``, whatever its record says.
    reviewed_exclusions_path: Path | None = None
    reviewed_exclusions: Mapping[str, ReviewedValue] = field(default_factory=dict)
    #: ``release_policy.direction_checks`` and its rows (ADR 0046 §8): ``analysis_id ->
    #: DirectionCheck``. A panel-filled Analysis is admitted only on its row's comparison.
    direction_checks_path: Path | None = None
    direction_checks: Mapping[str, DirectionCheck] = field(default_factory=dict)
    #: ``release_policy.ancestry_admissions`` and its rows (ADR 0046 §5): ``analysis_id ->
    #: AncestryAdmission``. An Analysis whose source label disagrees enters a single-ancestry
    #: Hybrid only on a row for the file it is read from.
    ancestry_admissions_path: Path | None = None
    ancestry_admissions: Mapping[str, AncestryAdmission] = field(default_factory=dict)
    #: ``release_policy.sample_size_overrides`` and its rows (#647): ``analysis_id ->
    #: SampleSizeOverride``. The value is the Analysis's ``sample_size`` in the resolver manifest and
    #: ``analyses.tsv``, in place of the metadata's; a case-control Analysis's counts must add to it.
    sample_size_overrides_path: Path | None = None
    sample_size_overrides: Mapping[str, SampleSizeOverride] = field(default_factory=dict)
    #: ``release_policy.sample_size_confirmations`` and its rows (#647): ``analysis_id ->
    #: SampleSizeConfirmation``, which settles the screen's n flag for the bytes it names.
    sample_size_confirmations_path: Path | None = None
    sample_size_confirmations: Mapping[str, SampleSizeConfirmation] = field(default_factory=dict)
    #: ``release_policy.effect_scale_screen`` (ADR 0046 §9): ``analysis_id -> ScaleScreen``, the
    #: screen's verdict for the file it read, which a new Analysis needs before it is resolved.
    effect_scale_screen_path: Path | None = None
    effect_scale_screen: Mapping[str, ScaleScreen] = field(default_factory=dict)


#: The Ancestry Assignment Method of an Analysis whose source has no allele
#: frequencies and whose release trusts its source super-population (#287).
SOURCE_TRUSTED_NO_AF: str = "source_trusted_no_af"

#: The reader a release uses when its Build Recipe names none.
DEFAULT_SOURCE_READER_CAPABILITY: str = "opengwasdb.gwas-ssf"

#: The reader a build command implies, for a command that reads one format and
#: takes no ``source-reader-capability`` flag: ``build-ragged-besd`` reads BESD
#: file sets, whose resolver reader is ``opengwasdb.besd`` (#291). Options are
#: passed to the command verbatim, so the release config cannot name it there.
COMMAND_READER_CAPABILITY: Mapping[str, str] = {"build-ragged-besd": "opengwasdb.besd"}


def load_candidate_configuration(path: Path, repo_root: Path) -> CandidateConfiguration:
    """Load the release config (``release_config``) and read the reviewed listings it names.

    The schema is the release config's: an unknown key, a missing required
    fact or a legacy Selection is refused there (#287). What is added here is
    only what candidate generation derives from it -- the resolver's reader
    capability and blocks, and the reviewed per-Analysis listings' contents.
    """
    return candidate_configuration(load_release_config(path, repo_root), repo_root)


def candidate_configuration(base: ReleaseConfig, repo_root: Path) -> CandidateConfiguration:
    """A loaded release config, with what candidate generation derives from it: :func:`load_candidate_configuration`."""
    config = CandidateConfiguration(
        base=base,
        label=base.label,
        access_posture=base.access_posture,
        trial=base.trial,
        description=base.description,
        notes=base.notes,
        defaults=dict(base.defaults),
        layout=base.build.layout,
        completion_state=base.build.completion_state,
        build_command=base.build.command,
        build_options=dict(base.build.options),
        post=dict(base.build.post),
        ancestry_block={
            "maf_floor": base.ancestry_maf_floor,
            "extraction_panel": base.ancestry_extraction_panel,
            "gates": dict(base.ancestry_gates),
        },
        effect_scale_block=dict(base.effect_scale),
        reader_capability=str(
            base.build.options.get("source-reader-capability")
            or COMMAND_READER_CAPABILITY.get(base.build.command)
            or DEFAULT_SOURCE_READER_CAPABILITY
        ),
        target_ancestry=base.selection_superpopulation,
        info_score_threshold=base.info_score_threshold,
        imputation_score_declarations=base.imputation_score_declarations,
        maf_threshold=base.maf_threshold,
        maf_filter_exempt_genotyping_technologies=base.maf_filter_exempt_genotyping_technologies,
        maf_filter_exempt_analyses_path=base.maf_filter_exempt_analyses_path,
        maf_filter_exempt_analyses=read_maf_filter_exempt_analyses(
            base.maf_filter_exempt_analyses_path
        ),
        effect_placeholder_exclusions_path=base.effect_placeholder_exclusions_path,
        effect_placeholder_exclusions=read_effect_placeholder_exclusions(
            base.effect_placeholder_exclusions_path
        ),
        sample_size_column_exclusions_path=base.sample_size_column_exclusions_path,
        sample_size_column_exclusions=read_sample_size_column_exclusions(
            base.sample_size_column_exclusions_path
        ),
        not_imputed=read_not_imputed_declaration(base.not_imputed_path),
        require_maf_filtered=base.require_maf_filtered,
        indexed_subsets=base.indexed_subsets,
        indexed_subsets_opt_out=base.indexed_subsets_opt_out,
        quality_check_overrides=dict(base.quality_check_overrides),
        trust_source_ancestry_without_af=base.trust_source_ancestry_without_af,
        keep_unassigned_ancestry_as_warning=base.keep_unassigned_ancestry_as_warning,
        ancestry_reference_declaration=(
            Path(repo_root) / "resources" / "reference-resources"
            / base.ancestry_reference_resource_id / "resource.yaml"
        ),
        liftover_chain_declaration=(
            Path(repo_root) / "resources" / "reference-resources"
            / base.liftover_chain_resource_id / "resource.yaml"
            if base.liftover_chain_resource_id
            else None
        ),
        completion=base.completion,
        p_value_tests_path=base.p_value_tests_path,
        p_value_tests=_reviewed(read_p_value_tests, base.p_value_tests_path),
        maf_threshold_overrides_path=base.maf_threshold_overrides_path,
        maf_threshold_overrides=_reviewed(
            read_maf_threshold_overrides, base.maf_threshold_overrides_path
        ),
        case_count_overrides_path=base.case_count_overrides_path,
        case_count_overrides=_reviewed(
            read_case_count_overrides, base.case_count_overrides_path
        ),
        effect_scale_decisions_path=base.effect_scale_decisions_path,
        effect_scale_decisions=_reviewed(
            read_effect_scale_decisions, base.effect_scale_decisions_path
        ),
        hits_decisions_path=base.hits_decisions_path,
        hits_decisions=_reviewed(read_hits_decisions, base.hits_decisions_path),
        reviewed_exclusions_path=base.reviewed_exclusions_path,
        reviewed_exclusions=_reviewed(read_reviewed_exclusions, base.reviewed_exclusions_path),
        direction_checks_path=base.direction_checks_path,
        direction_checks=_reviewed(read_direction_checks, base.direction_checks_path),
        ancestry_admissions_path=base.ancestry_admissions_path,
        ancestry_admissions=_reviewed(read_ancestry_admissions, base.ancestry_admissions_path),
        sample_size_overrides_path=base.sample_size_overrides_path,
        sample_size_overrides=_reviewed(read_sample_size_overrides, base.sample_size_overrides_path),
        sample_size_confirmations_path=base.sample_size_confirmations_path,
        sample_size_confirmations=_reviewed(read_sample_size_confirmations, base.sample_size_confirmations_path),
        effect_scale_screen_path=base.effect_scale_screen_path,
        effect_scale_screen=_reviewed(read_scale_screen, base.effect_scale_screen_path),
    )
    _require_exclusion_for_case_count_override(config)
    _require_decided_tiers(config)
    _require_one_review(config)
    return config


def _require_one_review(config: "CandidateConfiguration") -> None:
    """An Analysis the owner ordered out has no scale or hits decision too: one review decides it."""
    for table, listed in (("effect_scale_decisions", config.effect_scale_decisions),
                          ("hits_decisions", config.hits_decisions)):
        both = sorted(set(config.reviewed_exclusions) & set(listed))
        if both:
            raise CandidateError(
                f"{', '.join(both)}: release_policy.reviewed_exclusions removes it, and release_policy.{table} "
                "decides how it is kept; one review decides each Analysis (#643)"
            )


def _require_decided_tiers(config: "CandidateConfiguration") -> None:
    """Every decided scale has the one method tier that stores it, and no Analysis takes its
    case count from two reviewed tables."""
    for analysis_id, decision in config.effect_scale_decisions.items():
        decided_tier(analysis_id, None, config)
        if decision.counts and analysis_id in config.case_count_overrides:
            raise CandidateError(
                f"{analysis_id}: release_policy.effect_scale_decisions and case_count_overrides both give "
                "its case count; one reviewed table decides it"
            )


def decided_tier(analysis_id: str, tier: Any, config: "CandidateConfiguration") -> Any:
    """The method tier an Analysis is built through: its study design's, unless
    ``release_policy.effect_scale_decisions`` names another scale, when it is the one tier that
    stores that scale (ADR 0046 §9). A decided log odds therefore takes the case-control
    tier's ``binary_trait`` and ``case_control``, as ``rescale-effects`` writes them. A log
    scale no tier stores (a log hazard in a release of odds ratios) takes exactly what
    ``rescale-effects`` writes for it: that scale on both sides, ``binary_trait`` and
    ``case_control``. An SD scale no tier stores, or a scale two distinct tiers store, is refused."""
    decision = config.effect_scale_decisions.get(analysis_id)
    if decision is not None and decision.declared_standardised:
        # The source's effects are per SD of the trait as it gives them (#647): its own unit is SD, and
        # an SD estimated from its SEs, inflated by genomic control, would divide them again.
        return MethodTier(
            study_design=tier.study_design if tier is not None else "",
            stored_effect_scale="sd", original_effect_scale="sd",
            original_sd_method=DECLARED_STANDARDISED,
            sample_size_kind=tier.sample_size_kind if tier is not None else "total",
        )
    if decision is not None and decision.repair in STANDARDISED_REPAIRS:
        # Already per SD of the trait: an estimated SD would divide them again. The source's own
        # unit is recorded as it was, and the repair record says the conversion made it SD units.
        return MethodTier(
            study_design=tier.study_design if tier is not None else "",
            stored_effect_scale="sd", original_effect_scale=STANDARDISED_REPAIRS[decision.repair],
            original_sd_method="declared_standardised",
            sample_size_kind=tier.sample_size_kind if tier is not None else "total",
        )
    if decision is None or (tier is not None and tier.stored_effect_scale == decision.scale):
        return tier
    storing = sorted(
        {(t.stored_effect_scale, t.original_effect_scale, t.original_sd_method, t.sample_size_kind): t
         for t in config.base.method_tiers.values() if t.stored_effect_scale == decision.scale}.items()
    )
    if not storing and decision.scale in _LOG_SCALES:
        return MethodTier(
            study_design=tier.study_design if tier is not None else "",
            stored_effect_scale=decision.scale, original_effect_scale=decision.scale,
            original_sd_method="binary_trait", sample_size_kind="case_control",
        )
    if len(storing) != 1:
        raise CandidateError(
            f"{analysis_id}: release_policy.effect_scale_decisions builds it on {decision.scale}, but "
            f"{'no' if not storing else len(storing)} distinct method tier(s) in defaults.by_study_design "
            "store that scale; declare exactly one"
        )
    return storing[0][1]


#: Repairs whose copy is per SD of the trait by its own formula, and the source unit each records as
#: ``original_effect_scale``: ``z_to_beta`` estimates beta and SE from a Z-score, its row's frequency
#: and its n (ADR 0046 §9, #643). Built ``declared_standardised``, the one method that divides by no
#: SD; ``z_score`` and the copy's ``source_repairs.tsv`` fault say where the standardisation came from.
STANDARDISED_REPAIRS: Mapping[str, str] = {"z_to_beta": "z_score"}


#: The log scales, whose Analyses have no phenotype SD (opengwasdb ``effect_rescale._LOG_SCALES``).
_LOG_SCALES: frozenset[str] = frozenset({"log_or", "log_hazard"})


def _require_exclusion_for_case_count_override(config: "CandidateConfiguration") -> None:
    """A source whose ``n`` column is the case count has no per-variant sample size, so
    its ``n`` column must be excluded: it may not also be read as N."""
    missing = sorted(set(config.case_count_overrides) - set(config.sample_size_column_exclusions))
    if missing:
        raise CandidateError(
            f"{', '.join(missing)}: release_policy.case_count_overrides says the source's n column "
            "is the case count, so release_policy.sample_size_column_exclusions must list it too; "
            "otherwise the n column would be stored as the per-variant sample size"
        )


def _reviewed(
    read: Callable[[Path | None], dict[str, ReviewedValue]], path: Path | None
) -> dict[str, ReviewedValue]:
    try:
        return read(path)
    except ReviewedTableError as exc:
        raise CandidateError(str(exc)) from exc


#: The exact reviewed MAF-floor exemption table header
#: (``release_policy.maf_filter_exempt_analyses``); see ``analysis_maf_threshold``.
MAF_FILTER_EXEMPTION_COLUMNS: tuple[str, ...] = ("analysis_id", "reason")


def read_maf_filter_exempt_analyses(path: Path | None) -> dict[str, str]:
    """Read the reviewed per-Analysis MAF-floor exemptions, or ``{}`` when absent.

    The table is the operator's explicit, auditable record of *why* an Analysis
    carries no MAF floor -- for example an ``effect_allele_frequency`` column
    that is ``0.0`` on every row, which core reads as a missing frequency. The
    reason is kept so the exemption is a reviewed fact rather than an implicit
    ``NaN``. A duplicate or blank ``analysis_id``, a blank ``reason``, a
    different header, or an unreadable file is an error (never a skipped row).
    """
    return _read_reviewed_analysis_table(path, "MAF filter exemption")


#: The exact reviewed effect-placeholder exclusion table header
#: (``release_policy.effect_placeholder_exclusions``); same shape as the MAF exemptions.
EFFECT_PLACEHOLDER_EXCLUSION_COLUMNS: tuple[str, ...] = MAF_FILTER_EXEMPTION_COLUMNS


def read_effect_placeholder_exclusions(path: Path | None) -> dict[str, str]:
    """Read the reviewed per-Analysis effect-placeholder exclusions, or ``{}``.

    Some GWAS-SSF sources write an effect they did not estimate as
    ``±2.2250738585072014e-308`` (the smallest normal double: only the sign
    survives) with a ``standard_error`` of 0. Core derives a missing standard
    error from the effect and the p-value (opengwasdb#236) and only refuses an
    effect of exactly 0, so such a row is stored as an effect of ~0 with a
    standard error of ~1e-308. Until core refuses the placeholder itself, an
    Analysis carrying any such row is listed here and excluded as
    ``effect_placeholder_rows``, with the measured row counts as its reason.
    Validation is the MAF exemption table's: exact header, no blank or
    duplicate ``analysis_id``, non-empty ``reason``.
    """
    return _read_reviewed_analysis_table(path, "effect placeholder exclusion")


def read_sample_size_column_exclusions(path: Path | None) -> dict[str, str]:
    """Read the reviewed per-Analysis sample-size-column exclusions, or ``{}``.

    A source whose ``n`` column is not a sample size (GCST004772 and GCST006979 hold
    values from 0 to 1) is listed here with the measured range as its reason. The
    emitted ``analyses.tsv`` then carries ``sample_size_column_exclusion_reason`` for
    it, which a Dense or Hybrid build reads as "store no N" (opengwasdb ADR 0117,
    decision 6). Validation is the MAF exemption table's.
    """
    return _read_reviewed_analysis_table(path, "sample size column exclusion")


def read_not_imputed_declaration(path: Path | None) -> dict[str, str]:
    """The reviewed Analyses a Hybrid completion leaves Observed-Only, or ``{}`` (#618).

    ``release_policy.not_imputed`` names a JSON object of ``analysis_id`` to reason,
    the engine's ``complete-hybrid --not-imputed`` file contract, read by
    :func:`ogstores.bundle.read_not_imputed_table`: a duplicate key, a blank id or
    reason, or an empty object is refused.
    """
    if path is None:
        return {}
    try:
        return read_not_imputed_table(path)
    except ValueError as exc:
        raise CandidateError(f"release_policy.not_imputed: {exc}") from exc


def render_not_imputed_sidecar(config: "CandidateConfiguration", analyses_tsv: str) -> dict[str, str]:
    """``{"not_imputed.json": text}`` for a release that declares ``not_imputed``, else ``{}`` (#618).

    Every name must be an Analysis this release builds: a completion holds only
    those, and a name for anything else records a reason for nothing.
    """
    if not config.not_imputed:
        return {}
    unbuilt = not_imputed_unbuilt(config.not_imputed, csv.DictReader(analyses_tsv.splitlines(), delimiter="\t"))
    if unbuilt:
        raise CandidateError(
            f"release_policy.not_imputed names {', '.join(unbuilt)}, which this release does not build; "
            "a completion holds only built Analyses, so remove the name or the exclusion"
        )
    return {Path(NOT_IMPUTED_SIDECAR).name: render_not_imputed(config.not_imputed).decode("utf-8")}


def increment_not_imputed_sidecar(config: "CandidateConfiguration", analyses_tsv: str) -> dict[str, str]:
    """An Increment's own ``not_imputed.json``: the reviewed decisions for the Analyses it builds, or ``{}``.

    A collection's ``release_policy.not_imputed`` names Analyses of the whole collection; the
    Increment carries the names it builds, so its completion leaves them Observed-Only and
    the fold adds them to the bundle's table (ADR 0046 §3, review blocker 5).
    """
    if not config.not_imputed:
        return {}
    rows = list(csv.DictReader(analyses_tsv.splitlines(), delimiter="\t"))
    unbuilt = set(not_imputed_unbuilt(config.not_imputed, rows))
    own = {a: reason for a, reason in config.not_imputed.items() if a not in unbuilt}
    return {Path(NOT_IMPUTED_SIDECAR).name: render_not_imputed(own).decode("utf-8")} if own else {}


def _read_reviewed_analysis_table(path: Path | None, what: str) -> dict[str, str]:
    """``analysis_id -> reason`` from a reviewed two-column TSV, or ``{}`` when absent."""
    if path is None:
        return {}
    if not path.is_file():
        raise CandidateError(f"{what} table not found: {path}")
    found: dict[str, str] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if reader.fieldnames != list(MAF_FILTER_EXEMPTION_COLUMNS):
            raise CandidateError(
                f"{path}: expected exact TSV headers {MAF_FILTER_EXEMPTION_COLUMNS!r}"
            )
        for number, row in enumerate(reader, 2):
            if None in row or any(value is None for value in row.values()):
                raise CandidateError(f"{path}:{number}: malformed {what} row")
            analysis_id = row["analysis_id"].strip()
            reason = row["reason"].strip()
            if not analysis_id:
                raise CandidateError(f"{path}:{number}: analysis_id must be non-empty")
            if not reason:
                raise CandidateError(f"{path}:{number}: reason must be non-empty")
            if analysis_id in found:
                raise CandidateError(f"{path}:{number}: duplicate analysis_id {analysis_id!r}")
            found[analysis_id] = reason
    return found


def info_score_emission(
    declaration: ResolverRow | None, record: Mapping[str, Any] | None
) -> tuple[str, str, str, str]:
    """The four ``analyses.tsv`` INFO cells for one Analysis (stores #175).

    A numeric floor is emitted only on per-Analysis evidence, never on a
    capability-wide allowlist: the Analysis must carry an approved declaration,
    its resolver record must report a usable ``info_score_state``
    (``disabled``/``filtered``) with at least one usable score, and its
    fingerprint must still bind that exact declaration. Every other Analysis --
    undeclared, a legacy record without the new diagnostics, or a declared one
    whose evidence is unusable -- emits literal ``NaN`` and empty triple cells.
    A declared Analysis with zero usable scores (record state
    ``no_usable_scores``) is *included* and emits ``NaN``, not excluded (#176).
    """
    if declaration is None or not declaration.imputation_score_column:
        return ("NaN", "", "", "")
    diagnostics = record_section(record, "diagnostics")
    if diagnostics.get("info_score_state") not in USABLE_INFO_SCORE_STATES:
        return ("NaN", "", "", "")
    usable = diagnostics.get("info_rows_usable")
    if not _positive_int(usable):
        return ("NaN", "", "", "")
    resolution_config = record_section(
        record_section(record, "fingerprints"), "resolution_config"
    )
    if resolution_config.get("info_score_threshold") != float(declaration.info_score_threshold):
        return ("NaN", "", "", "")
    for key in SCORE_DECLARATION_COLUMNS[1:]:
        if resolution_config.get(key) != getattr(declaration, key):
            return ("NaN", "", "", "")
    return (
        declaration.info_score_threshold,
        declaration.imputation_score_column,
        declaration.imputation_score_kind,
        declaration.imputation_score_provenance,
    )


def _positive_int(value: Any) -> bool:
    """True only for a real, strictly positive ``int`` (a bool is not a count)."""
    return type(value) is int and value > 0


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def maf_threshold_emission(
    declaration: ResolverRow | None, record: Mapping[str, Any] | None
) -> str:
    """The ``analyses.tsv`` MAF cell for one Analysis (stores #176).

    A numeric floor is emitted only on per-Analysis resolver evidence: the
    Analysis's manifest row must carry a numeric ``maf_threshold``, its resolver
    record must report a usable ``maf_state`` (``disabled``/``filtered``), and
    its fingerprint must still bind that exact value. Every other Analysis --
    no configured default, an exempt genotyping technology, a legacy record
    without the diagnostics, or a changed fingerprint -- emits literal ``NaN``.
    """
    if declaration is None or declaration.maf_threshold in ("", "NaN"):
        return "NaN"
    diagnostics = record_section(record, "diagnostics")
    if diagnostics.get("maf_state") not in USABLE_MAF_STATES:
        return "NaN"
    resolution_config = record_section(
        record_section(record, "fingerprints"), "resolution_config"
    )
    try:
        wanted = float(declaration.maf_threshold)
    except ValueError:
        return "NaN"
    if resolution_config.get("maf_threshold") != wanted:
        return "NaN"
    return declaration.maf_threshold


def analysis_maf_threshold(
    row: SourceInventoryRow, config: CandidateConfiguration, metadata: AnalysisMetadata | None
) -> str:
    """The manifest ``maf_threshold`` for one Analysis: the default, an override, or ``NaN``.

    An Analysis is exempt when ``release_policy.maf_filter_exempt_analyses`` lists it
    (the operator's reviewed reason is carried into the resolution receipt), or
    when it has non-empty technology metadata and *every* technology is in
    ``release_policy.maf_filter_exempt_genotyping_technologies``. Missing technology
    metadata is never an exemption (#176). An Analysis that
    ``release_policy.maf_threshold_overrides`` lists takes its reviewed floor
    instead of the default (opengwasdb#371); one that is also exempt is refused,
    because the two reviewed facts contradict each other.
    """
    if config.maf_threshold is None:
        return "NaN"
    override = config.maf_threshold_overrides.get(row.analysis_id)
    exempt_by = _maf_exemption(row, config, metadata)
    if override is not None and exempt_by:
        raise CandidateError(
            f"{row.analysis_id}: release_policy.maf_threshold_overrides raises its MAF floor "
            f"to {override.value}, and {exempt_by} exempts it from any floor"
        )
    if exempt_by:
        return "NaN"
    return override.value if override is not None else config.maf_threshold


def _maf_exemption(
    row: SourceInventoryRow, config: CandidateConfiguration, metadata: AnalysisMetadata | None
) -> str:
    """Which reviewed rule exempts the Analysis from the MAF floor, or ``""``."""
    if row.analysis_id in config.maf_filter_exempt_analyses:
        return "release_policy.maf_filter_exempt_analyses"
    exempt = set(config.maf_filter_exempt_genotyping_technologies)
    technologies = metadata.genotyping_technologies if metadata else []
    if exempt and technologies and all(technology in exempt for technology in technologies):
        return "release_policy.maf_filter_exempt_genotyping_technologies"
    return ""


# ---------------------------------------------------------------------------
# Per-Analysis source metadata (the frozen Source Metadata Table)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnalysisMetadata:
    """One Analysis's source metadata, from the frozen Source Metadata Table (#283, #287).

    The frozen Source Inventory records selection identity, the exact source
    path and readiness; the per-Analysis metadata is the Source Metadata
    Table's, frozen beside the inventory and checksummed into its provenance
    (``freeze.load_frozen_connectors``). Reading it is a join on an already
    frozen Selection, not a second selection: membership is the inventory's.
    A blank cell means the source supplied no value; the release config's
    ``defaults`` fill the collection-wide ones when rows are rendered.

    The source's own ontology term is carried verbatim. Its Trait Ontology
    Mapping is the shared step's (#286, ADR 0036 step 5), run after
    verification by :func:`map_candidate_trait_ontologies`; until then
    ``trait_ontology`` is ``None`` and a bundle row cannot be rendered.
    """

    analysis_id: str
    #: The Source Trait Label (``source_trait_label``).
    source_label: str
    #: ``source_trait_ontology_id``, verbatim: a CURIE, a URI or a comma-separated list.
    source_trait_ontology_id: str
    #: ``source_trait_ontology_label``, verbatim.
    source_trait_ontology_label: str
    publication_pmid: str
    first_author: str
    n_cases: str
    n_controls: str
    sample_size: str
    #: The Source Ancestry Label, verbatim provenance; never Assigned Ancestry.
    source_ancestry_label: str = ""
    #: The super-population the source declares; never Assigned Ancestry.
    source_superpopulation: str = ""
    publication_doi: str = ""
    consortium: str = ""
    license: str = ""
    source_genome_build: str = ""
    #: ``genotyping_technology``: ``;``-joined in source order, blank when unrecorded.
    genotyping_technology: str = ""
    #: The target annotation (``ANALYSIS_TARGETS_COLUMNS`` but ``analysis_id``),
    #: blank for an Analysis with no molecular target (#300).
    target_assay_id: str = ""
    target_symbol: str = ""
    target_ensembl_gene_id: str = ""
    target_chromosome: str = ""
    target_start: str = ""
    target_end: str = ""
    target_mhc: str = ""
    target_is_aggregate: str = ""
    target_resolution_method: str = ""
    target_rows: str = ""
    tissue: str = ""
    context: str = ""
    #: The probe the Analysis reads in a BESD file set (``source_probe_id``, #291).
    source_probe_id: str = ""
    #: The unit the source states its effects in (``original_effect_scale``, #647): ``None`` when
    #: the table does not carry the column, so the method tier's says it; blank when it does and
    #: the source states none.
    original_effect_scale: str | None = None
    #: The Store's Analysis id, when the table declares one (``analysis_id``,
    #: #288). Blank means the pipeline's default, ``analysis_id`` above: a Source
    #: Collection whose ids are namespaced, or otherwise not its source's, says
    #: so here, and this is the id the bundle reports.
    store_analysis_id: str = ""
    #: ``analysis_group_id`` when the table declares one (#288); else the release
    #: config's collection-wide default.
    analysis_group_id: str = ""
    #: The repair the frozen Acquisition Manifest says this Analysis's file carries
    #: (``repair``, ADR 0046 §9), blank for an unrepaired file.
    acquisition_repair: str = ""
    #: That file's whole Acquisition Manifest lineage, ``None`` for a file acquisition did not
    #: change: a repaired copy's original and what the copy was made with (#643).
    acquisition_lineage: Lineage | None = None
    trait_ontology: TraitOntologyMapping | None = None

    @property
    def genotyping_technologies(self) -> list[str]:
        """The recorded technologies, in source order; ``[]`` when unrecorded."""
        return [part.strip() for part in self.genotyping_technology.split(";") if part.strip()]

    @property
    def targeted(self) -> bool:
        return any(getattr(self, column) for column in ANALYSIS_TARGETS_COLUMNS[1:])

    @property
    def analysis_label(self) -> str:
        """The Analysis Label: the target gene's symbol, the assay for an aggregate (#141)."""
        if self.target_is_aggregate == "true":
            return self.target_assay_id
        return self.target_symbol or self.source_label


def read_analysis_metadata(
    provenance_path: Path, analysis_ids: Iterable[str]
) -> dict[str, AnalysisMetadata]:
    """Read ``analysis_ids``' rows of the Source Metadata Table frozen with the inventory.

    The frozen table is checked against the sha256 its provenance records
    before it is read. A selected ready Analysis with no row cannot have
    schema-valid metadata, so it fails loudly rather than being emitted with a
    guessed label or a fabricated case count.
    """
    try:
        table, acquired = load_frozen_connectors(provenance_path)
    except FreezeError as exc:
        raise CandidateError(
            f"cannot read the frozen Source Metadata Table: {exc}. Freeze the Source "
            "Inventory with the shared freeze (pixi run inventory-freeze, or the "
            "pipeline's freeze stage) so its connectors are frozen beside it"
        ) from exc
    wanted = sorted(set(analysis_ids))
    missing = [analysis_id for analysis_id in wanted if analysis_id not in table]
    if missing:
        raise CandidateError(
            f"the frozen Source Metadata Table {table.path} has no row for {len(missing)} "
            f"selected ready Analysis/Analyses: {', '.join(missing[:10])}"
        )
    found: dict[str, AnalysisMetadata] = {}
    for analysis_id in wanted:
        row = table.row(analysis_id)
        found[analysis_id] = AnalysisMetadata(
            analysis_id=analysis_id,
            store_analysis_id=row.get("analysis_id", ""),
            analysis_group_id=row.get("analysis_group_id", ""),
            source_label=row.get("source_trait_label", ""),
            source_trait_ontology_id=row.get("source_trait_ontology_id", ""),
            source_trait_ontology_label=row.get("source_trait_ontology_label", ""),
            publication_pmid=row.get("publication_pmid", ""),
            first_author=row.get("first_author", ""),
            n_cases=row.get("n_cases", ""),
            n_controls=row.get("n_controls", ""),
            sample_size=row.get("sample_size", ""),
            source_ancestry_label=row.get("source_ancestry_label", ""),
            source_superpopulation=row.get("source_superpopulation", ""),
            publication_doi=row.get("publication_doi", ""),
            consortium=row.get("consortium", ""),
            license=row.get("license", ""),
            source_genome_build=row.get("source_genome_build", ""),
            genotyping_technology=row.get("genotyping_technology", ""),
            tissue=row.get("tissue", ""),
            context=row.get("context", ""),
            source_probe_id=row.get("source_probe_id", ""),
            original_effect_scale=(row.get("original_effect_scale", "")
                                   if "original_effect_scale" in table.columns else None),
            acquisition_repair=_acquisition_repair(acquired, analysis_id),
            acquisition_lineage=acquired.entry(analysis_id).lineage if analysis_id in acquired else None,
            **{column: row.get(column, "") for column in ANALYSIS_TARGETS_COLUMNS[1:]},
        )
    return found


def _acquisition_repair(acquired: Any, analysis_id: str) -> str:
    """The repair the Acquisition Manifest records for the Analysis's file, or blank."""
    if analysis_id not in acquired:
        return ""
    lineage = acquired.entry(analysis_id).lineage
    return lineage.repair if lineage is not None else ""


#: Acquisition's evidence a bundle carries (#300): the run record's
#: ``evidence`` key -> the sidecar it becomes.
ACQUISITION_EVIDENCE_SIDECARS: Mapping[str, str] = {
    "filter_summary": "filter_summary.tsv",
    "sparse_regions": "sparse_regions.tsv",
}
#: The repaired sources the Selection reads (ADR 0046 §9), from their Acquisition Manifest
#: lineage: what a forced rebuild of a rescaled release checks (``amendment.SOURCE_REPAIRS_SIDECAR``).
SOURCE_REPAIRS_SIDECAR = Path(bundle_module.SOURCE_REPAIRS_SIDECAR).name
#: The lifted files a release's rows read (ADR 0046 §3, #643), from their Acquisition Manifest ``lift``.
SOURCE_LIFTS_SIDECAR = Path(bundle_module.SOURCE_LIFTS_SIDECAR).name
SOURCE_REPAIRS_COLUMNS: tuple[str, ...] = bundle_module.SOURCE_REPAIRS_COLUMNS


def acquisition_evidence(config: ReleaseConfig, analysis_ids: Iterable[str]) -> dict[str, str]:
    """The Selection's rows of what acquisition recorded about its filtering, as sidecars (#300).

    A region-filtered acquisition records each file's plan and counts and
    checksums them in its run record (``evidence``), which freeze checksums
    into the provenance as the pass lineage. Each file's header and the rows
    of ``analysis_ids`` are carried verbatim, in file order, after both
    checksums are checked. A release with no region policy carries nothing.

    Nothing is carried, and the candidate is refused, unless the frozen
    acquisition is filtered to this release config's region policy
    (``region_filtered_acquisition.region_lineage_problems``, #282 review).
    Preflight checks the same, and this checks it again however the stages
    were run.
    """
    provenance_path = config.inventory_provenance_path
    try:
        table, manifest = load_frozen_connectors(provenance_path)
        evidence = frozen_evidence(provenance_path)
    except InventoryError as exc:
        raise CandidateError(
            f"cannot check the frozen acquisition against the release's region policy: {exc}"
        ) from exc
    problems = region_lineage_problems(config, table, manifest, evidence)
    if problems:
        raise CandidateError(
            "the frozen acquisition is not filtered to the release's region policy:\n  - "
            + "\n  - ".join(problems)
        )
    wanted = set(analysis_ids)
    carried: dict[str, str] = {}
    for name, sidecar in ACQUISITION_EVIDENCE_SIDECARS.items():
        if name in evidence:
            lines = evidence[name][1].splitlines(True)
            carried[sidecar] = "".join(lines[:1] + [line for line in lines[1:] if line.split("\t", 1)[0] in wanted])
    repairs = source_repairs(manifest, wanted)
    if repairs:
        carried[SOURCE_REPAIRS_SIDECAR] = repairs
    lifts = source_lifts(manifest, wanted)
    if lifts:
        carried[SOURCE_LIFTS_SIDECAR] = lifts
    return carried


def bundle_source_repairs(evidence: Mapping[str, str], analyses_tsv: str) -> dict[str, str]:
    """``source_repairs.tsv`` and ``source_lifts.tsv`` as the bundle or Increment carrying `analyses_tsv`
    holds them, or nothing.

    Acquisition records a repair or a lift by the source's id; the bundle names the Analysis by its
    own (``source_analysis_id`` -> ``analysis_id``, #288), and keeps the rows of the Analyses it
    emits, so an Increment carries only its own. Empty when none reads a repaired or lifted file,
    so every other bundle and increment is what it was.
    """
    carried: dict[str, str] = {}
    for name in (SOURCE_REPAIRS_SIDECAR, SOURCE_LIFTS_SIDECAR):
        text = evidence.get(name, "")
        if not text:
            continue
        header, rows = read_sidecar_text(analyses_tsv)
        store_id = {r[header.index("source_analysis_id")]: r[header.index("analysis_id")] for r in rows}
        head, *lines = text.splitlines(True)
        kept = []
        for line in lines:
            source_id, rest = line.split("\t", 1)
            if source_id in store_id:
                kept.append(f"{store_id[source_id]}\t{rest}")
        if kept:
            carried[name] = head + "".join(kept)
    return carried


def source_lifts(acquired: AcquisitionManifest | None, analysis_ids: Iterable[str]) -> str:
    """``source_lifts.tsv``: each of ``analysis_ids`` whose file was lifted to GRCh38, or blank (ADR 0046 §3).

    One row per lifted file, from its Acquisition Manifest lineage: the original's checksum, the
    lifted file's (the row's ``checksum``), and the lift. Blank when none is lifted.
    """
    if acquired is None:
        return ""
    lines = [
        bundle_module.lift_row(analysis_id, entry.lineage.original_sha256, entry.sha256, entry.lineage.lift)
        for analysis_id in sorted(set(analysis_ids)) if analysis_id in acquired
        for entry in (acquired.entry(analysis_id),)
        if entry.lineage is not None and entry.lineage.lift is not None
    ]
    if not lines:
        return ""
    return "\t".join(bundle_module.SOURCE_LIFTS_COLUMNS) + "\n" + "".join(f"{line}\n" for line in lines)


def source_repairs(acquired: AcquisitionManifest | None, analysis_ids: Iterable[str]) -> str:
    """``source_repairs.tsv``: each of ``analysis_ids`` whose file is a repaired copy, or blank.

    One row per repaired file, from its Acquisition Manifest lineage: the repair and fault, the
    original's checksum and the copy's, which is the row's ``checksum``. Blank when none is
    repaired, so every other bundle carries what it did.
    """
    if acquired is None:
        return ""
    lines = []
    for analysis_id in sorted(set(analysis_ids)):
        if analysis_id not in acquired:
            continue
        entry = acquired.entry(analysis_id)
        if entry.lineage is None or not entry.lineage.repair:
            continue
        lineage = entry.lineage
        parameters = bundle_module.repair_parameters_text(lineage.repair_parameters) if lineage.repair_parameters else ""
        lines.append("\t".join(
            (analysis_id, lineage.repair, lineage.fault, lineage.original_sha256, entry.sha256, parameters)))
    if not lines:
        return ""
    return "\t".join(SOURCE_REPAIRS_COLUMNS) + "\n" + "".join(f"{line}\n" for line in lines)


def trait_sources(metadata: Mapping[str, AnalysisMetadata]) -> list[SourceTrait]:
    """The Trait Ontology Mapping step's input: each Analysis's source trait columns."""
    return [
        SourceTrait(
            analysis_id=analysis_id,
            label=resolved.source_label,
            ontology_id=resolved.source_trait_ontology_id,
            ontology_label=resolved.source_trait_ontology_label,
            molecular=any(getattr(resolved, column) for column in MOLECULAR_COLUMNS),
        )
        for analysis_id, resolved in sorted(metadata.items())
    ]


def map_candidate_trait_ontologies(
    metadata: Mapping[str, AnalysisMetadata],
    table: CanonicalTraitMappingTable,
) -> tuple[dict[str, AnalysisMetadata], TraitOntologyMappingRun]:
    """Run the shared Trait Ontology Mapping step over every Analysis (#286).

    Returns the metadata with each Analysis's ``trait_ontology`` set, and the
    run, whose provenance validation.yaml records. A source term in a form the
    step cannot normalise fails the run, naming the Analysis and the term.
    """
    try:
        run = map_trait_ontologies(trait_sources(metadata), table)
    except TraitOntologyMappingError as exc:
        raise CandidateError(f"Trait Ontology Mapping failed: {exc}") from exc
    mapped = {
        analysis_id: replace(resolved, trait_ontology=run.mappings[analysis_id])
        for analysis_id, resolved in metadata.items()
    }
    return mapped, run


# ---------------------------------------------------------------------------
# Canonical resolver manifest
# ---------------------------------------------------------------------------


SCORE_DECLARATION_COLUMNS: tuple[str, ...] = (
    "analysis_id", "imputation_score_column", "imputation_score_kind",
    "imputation_score_provenance",
)


def collection_analysis_ids(provenance_path: Path) -> frozenset[str] | None:
    """Every Analysis the Source Collection intends, from the connector originals freeze read.

    A frozen inventory keeps only its Selection's rows; the collection is the
    originals its provenance names and checksums (``freeze.load_collection_intent``).
    A completeness proof refuses a missing original; a caller here can do
    without the collection, so it gives ``None`` when an original is not on
    this host. One there with another checksum is not the collection that was
    frozen, and is refused.
    """
    try:
        return frozenset(load_collection_intent(provenance_path).analysis_ids)
    except OriginalMissingError:
        return None
    except FreezeError as exc:
        raise CandidateError(f"cannot read the Source Collection's intent: {exc}") from exc


def read_imputation_score_declarations(
    path: Path | None,
    analysis_ids: Iterable[str],
    collection_ids: Callable[[], frozenset[str] | None] | None = None,
) -> dict[str, tuple[str, str, str]]:
    """Read reviewed per-Analysis provider citations, never source-header guesses.

    A citation is required but its scientific independence requires human review.

    The table is the Source Collection's, so several Selections can share it
    (#287): a declaration may name an Analysis outside ``analysis_ids`` when the
    collection intends it (``collection_ids``), and only the Selection's are
    returned. A declaration the collection does not intend is refused, and so
    is one outside the Selection when the collection cannot be read to check it.
    """
    if path is None:
        return {}
    if not path.is_file():
        raise CandidateError(f"imputation score declaration table not found: {path}")
    known = set(analysis_ids)
    found: dict[str, tuple[str, str, str]] = {}
    outside: list[tuple[int, str]] = []
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if reader.fieldnames != list(SCORE_DECLARATION_COLUMNS):
            raise CandidateError(
                f"{path}: expected exact TSV headers {SCORE_DECLARATION_COLUMNS!r}"
            )
        for number, row in enumerate(reader, 2):
            if None in row or any(value is None for value in row.values()):
                raise CandidateError(f"{path}:{number}: malformed declaration row")
            analysis_id = row["analysis_id"].strip()
            if not analysis_id:
                raise CandidateError(f"{path}:{number}: unknown analysis_id {analysis_id!r}")
            if analysis_id in found:
                raise CandidateError(f"{path}:{number}: duplicate analysis_id {analysis_id!r}")
            column, kind, provenance = (
                row[name] for name in SCORE_DECLARATION_COLUMNS[1:]
            )
            if not column or column != column.strip() or any(c in column for c in "\r\n\t"):
                raise CandidateError(
                    f"{path}:{number}: imputation_score_column must be an exact "
                    "non-empty header name"
                )
            if kind not in INFO_SCORE_KINDS:
                raise CandidateError(f"{path}:{number}: invalid imputation_score_kind {kind!r}")
            if not provenance or not provenance.strip() or any(c in provenance for c in "\r\n\t"):
                raise CandidateError(
                    f"{path}:{number}: imputation_score_provenance requires "
                    "independent provider evidence"
                )
            found[analysis_id] = (column, kind, provenance)
            if analysis_id not in known:
                outside.append((number, analysis_id))
    if outside:
        collection = collection_ids() if collection_ids is not None else None
        if collection is None:
            raise CandidateError(
                f"{path}: {len(outside)} declaration(s) name Analyses outside this Selection "
                f"(first {outside[0][1]!r}, line {outside[0][0]}), and the collection's Source "
                "Metadata Table and Acquisition Manifest are not available to check that the "
                "collection intends them"
            )
        for number, analysis_id in outside:
            if analysis_id not in collection:
                raise CandidateError(
                    f"{path}:{number}: unknown analysis_id {analysis_id!r}: the Source "
                    "Collection does not intend it"
                )
    return {analysis_id: found[analysis_id] for analysis_id in found if analysis_id in known}


@dataclass(frozen=True)
class ResolverRow:
    """One row of the canonical resolver manifest."""

    analysis_id: str
    source_file: str
    source_reader_capability: str
    stored_effect_scale: str
    original_sd_method: str
    sample_size: str
    checksum: str
    checksum_algorithm: str
    size_bytes: str
    #: The Analysis's declared build, else the release config's default: the
    #: value ``render`` emits. The resolver refuses a row without one
    #: (opengwasdb#277), and is never handed a ``--source-build`` fallback.
    source_genome_build: str = ""
    info_score_threshold: str = "NaN"
    imputation_score_column: str = ""
    imputation_score_kind: str = ""
    imputation_score_provenance: str = ""
    #: The per-Analysis MAF floor: the configured default, or literal ``NaN``
    #: for a no-MAF-filter release or a MAF-exempt genotyping technology.
    maf_threshold: str = "NaN"
    #: The ``.epi`` probe a BESD Analysis reads in the file set ``source_file`` is the
    #: prefix of; blank for every other source (#291).
    source_probe_id: str = ""
    #: The test the source's p-value comes from (opengwasdb#371). No default: the
    #: resolver refuses a row without it.
    p_value_test: str = field(kw_only=True)
    #: ``reference_panel`` when the file's frequencies are the LD panel's, else blank
    #: (opengwasdb ADR 0123); with it, the publication's super-population.
    eaf_source: str = field(default="", kw_only=True)
    assigned_ancestry: str = field(default="", kw_only=True)
    #: Why this row may not be resolved (a decided repair its file lacks, a panel source with
    #: no publication ancestry), or blank. Kept, not raised, while the whole inventory is
    #: derived: only the rows a run resolves are refused (:func:`render_resolver_manifest`).
    refusal: str = field(default="", kw_only=True, compare=False)

    def as_dict(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in (*RESOLVER_MANIFEST_COLUMNS, *PANEL_RESOLVER_COLUMNS)}


def _case_counts_of(
    analysis_id: str, metadata: Any, tier: Any, config: "CandidateConfiguration"
) -> tuple[str, str, str]:
    """The Analysis's ``(sample_size, n_cases, n_controls)``: :func:`_recorded_counts_of`, with a
    reviewed total (``release_policy.sample_size_overrides``, #647) in place of its ``sample_size``.

    The engine estimates the phenotype SD from that total, so it must be the sample's. An override
    that repeats the recorded total changes nothing and is refused; one for a case-control Analysis
    must equal its cases and controls, the metadata's or those a reviewed row corrects, and one
    beside a ``case_count_overrides`` row must give the total that row derives.
    """
    sample_size, cases, controls = _recorded_counts_of(analysis_id, metadata, tier, config)
    override = config.sample_size_overrides.get(analysis_id)
    if override is None:
        return sample_size, cases, controls
    recorded = metadata.sample_size if metadata else ""
    if _whole_count(recorded) == int(override.sample_size):
        raise CandidateError(
            f"{analysis_id}: release_policy.sample_size_overrides repeats the recorded sample_size {recorded}; "
            "an override corrects a wrong total, so remove the row"
        )
    if analysis_id in config.case_count_overrides and sample_size != override.sample_size:
        raise CandidateError(
            f"{analysis_id}: release_policy.sample_size_overrides gives {override.sample_size} and "
            f"case_count_overrides {sample_size} as its total; the two reviewed tables must agree"
        )
    counted = _whole_count(cases or ""), _whole_count(controls or "")
    if tier.sample_size_kind == "case_control" or all(c is not None for c in counted):
        if None in counted or sum(counted) != int(override.sample_size):
            added = "" if None in counted else f" add to {sum(counted)}"
            raise CandidateError(
                f"{analysis_id}: release_policy.sample_size_overrides gives {override.sample_size}, but its "
                f"n_cases {cases or '(none)'} and n_controls {controls or '(none)'}{added or ' are not both counts'}, "
                f"not {override.sample_size}: correct the counts by case_count_overrides or an "
                "effect_scale_decisions row, or the total agrees with them"
            )
    return override.sample_size, cases, controls


def _recorded_counts_of(
    analysis_id: str, metadata: Any, tier: Any, config: "CandidateConfiguration"
) -> tuple[str, str, str]:
    """The Analysis's ``(sample_size, n_cases, n_controls)``: its reviewed case count with
    ``n_cases + n_controls``, else the study metadata's. A reviewed effect-scale decision's
    counts replace the metadata's counts and keep its ``sample_size``, as ``rescale-effects``
    does: they are estimated for the same sample (ADR 0046 §10)."""
    decision = config.effect_scale_decisions.get(analysis_id)
    if decision is not None and decision.counts:
        return (metadata.sample_size if metadata else ""), decision.n_cases, decision.n_controls
    override = config.case_count_overrides.get(analysis_id)
    if override is None:
        return (
            (metadata.sample_size if metadata else ""), (metadata.n_cases if metadata else ""),
            (metadata.n_controls if metadata else ""),
        )
    controls = _whole_count((metadata.n_controls if metadata else ""))
    if tier.sample_size_kind != "case_control":
        raise CandidateError(
            f"{analysis_id}: release_policy.case_count_overrides names an Analysis whose method "
            "tier is not case-control, so it has no case count"
        )
    if controls is None:
        raise CandidateError(
            f"{analysis_id}: release_policy.case_count_overrides needs a whole-number n_controls "
            f"to derive sample_size, not {(metadata.n_controls if metadata else '')!r}"
        )
    return str(int(override.value) + controls), override.value, (metadata.n_controls if metadata else "")


def _whole_count(cell: str) -> int | None:
    """A recorded count read exactly (``4000`` and ``4000.0`` alike), or ``None`` if it is not a
    non-negative whole number. The cell itself is never rewritten."""
    try:
        number = Decimal(cell.strip())
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        return None
    return int(number)


def source_keyed_policy(
    rows: Sequence[SourceInventoryRow],
    config: "CandidateConfiguration",
    metadata: Mapping[str, AnalysisMetadata],
    *,
    refuse_unknown: bool = True,
) -> "CandidateConfiguration":
    """``config`` with its reviewed ``analysis_id`` tables re-keyed from registry ids to source ids.

    The reviewed tables name an Analysis by the id the Store reports (``analyses.tsv``'s
    ``analysis_id``, which a connector may declare apart from the source's, #288). Resolution
    and the resolver manifest are keyed by the source id, so each table is resolved
    against the ready Analyses' registry ids here, once, before anything reads it. A
    case-count override or column exclusion naming no ready Analysis's registry id is refused.
    """
    by_registry = {
        (metadata[row.analysis_id].store_analysis_id if row.analysis_id in metadata else "")
        or row.analysis_id: row.analysis_id
        for row in rows
        if row.ready
    }
    for table, listed in (
        ("case_count_overrides", config.case_count_overrides),
        ("sample_size_column_exclusions", config.sample_size_column_exclusions),
        ("effect_scale_decisions", config.effect_scale_decisions),
        ("hits_decisions", config.hits_decisions),
        ("reviewed_exclusions", config.reviewed_exclusions),
        ("direction_checks", config.direction_checks),
        ("ancestry_admissions", config.ancestry_admissions),
        ("sample_size_overrides", config.sample_size_overrides),
        ("sample_size_confirmations", config.sample_size_confirmations),
    ):
        unknown = sorted(set(listed) - set(by_registry))
        if unknown and refuse_unknown:
            raise CandidateError(
                f"{', '.join(unknown)}: release_policy.{table} lists an Analysis the release does not "
                "include (no ready Analysis is registered under that id)"
            )

    def rekey(table: Mapping[str, Any]) -> dict[str, Any]:
        return {by_registry[key]: value for key, value in table.items() if key in by_registry}

    return replace(
        config,
        case_count_overrides=rekey(config.case_count_overrides),
        sample_size_column_exclusions=rekey(config.sample_size_column_exclusions),
        maf_threshold_overrides=rekey(config.maf_threshold_overrides),
        p_value_tests=rekey(config.p_value_tests),
        effect_scale_decisions=rekey(config.effect_scale_decisions),
        hits_decisions=rekey(config.hits_decisions),
        reviewed_exclusions=rekey(config.reviewed_exclusions),
        direction_checks=rekey(config.direction_checks),
        ancestry_admissions=rekey(config.ancestry_admissions),
        sample_size_overrides=rekey(config.sample_size_overrides),
        sample_size_confirmations=rekey(config.sample_size_confirmations),
        # A screen covers more than a release reads: rows outside it are dropped, never refused.
        effect_scale_screen=rekey(config.effect_scale_screen),
    )


#: ``eaf_source`` of an Analysis whose frequencies are the LD panel's (opengwasdb ADR 0123).
REFERENCE_PANEL_EAF_SOURCE: str = "reference_panel"
#: The observed MAF floor of such an Analysis, set, not derived from the panel's frequencies
#: (ADR 0046 §8). A reviewed ``maf_threshold_overrides`` row still replaces it.
PANEL_MAF_THRESHOLD: str = "0.01"
#: The SD method that reads a file's frequencies, and the one it becomes when they are the panel's.
_SOURCE_MAF_METHOD, _REFERENCE_MAF_METHOD = "estimated_from_source_maf", "estimated_from_reference_maf"


def analysis_panel_fill(
    row: SourceInventoryRow, metadata: AnalysisMetadata | None = None
) -> panel_frequency.PanelFill | None:
    """The panel record of the row's file (#640), or ``None`` when its frequencies are the study's.

    Read from the ``<id>.frequency.json`` beside the file, bound to the inventory's sha256
    (``panel_frequency.panel_fill``); the file itself is never opened. A repaired copy of a
    filled file has its record beside the original, so the marker follows the repair's
    lineage checksum by checksum: the copy is the row's sha256, its Acquisition Manifest
    lineage names the original's, and the record must name that one (#643). A file lifted with
    its study's others (``shared_variants``) took its frequencies in the lift, so its ``lift``
    lineage names the panel.
    """
    if not row.data_file:
        return None
    try:
        fill = panel_frequency.panel_fill(Path(row.data_file), row.sha256)
        lineage = metadata.acquisition_lineage if metadata is not None else None
        if fill is None and lineage is not None and lineage.repair and lineage.original_sha256:
            fill = panel_frequency.panel_fill(Path(lineage.original_location), lineage.original_sha256)
    except panel_frequency.FrequencyError as exc:
        raise CandidateError(f"{row.analysis_id}: {exc}") from exc
    if fill is None and lineage is not None and lineage.lift and lineage.lift.get(bundle_module.LIFT_PANEL_KEY):
        return panel_frequency.PanelFill(eaf_source=REFERENCE_PANEL_EAF_SOURCE, fill_gaps=False)
    return fill


def analysis_eaf_source(row: SourceInventoryRow, metadata: AnalysisMetadata | None = None) -> str:
    """``reference_panel`` when some or all of the row's file's frequencies are the panel's, else blank."""
    fill = analysis_panel_fill(row, metadata)
    return fill.eaf_source if fill is not None else ""


def _panel_sd_method(method: str, eaf_source: str) -> str:
    """The SD method of an Analysis: one estimated from the frequencies its file holds is
    ``estimated_from_reference_maf`` when they are the panel's (opengwasdb ADR 0123)."""
    if eaf_source == REFERENCE_PANEL_EAF_SOURCE and method == _SOURCE_MAF_METHOD:
        return _REFERENCE_MAF_METHOD
    return method


def decided_repair_refusal(
    analysis_id: str, decision: EffectScaleDecision | None, metadata: AnalysisMetadata | None
) -> str:
    """Why an Analysis may not be resolved from its file, or blank.

    A decision's repair (ADR 0046 §9) must be the repair the frozen Acquisition Manifest
    records for the file: resolving the original would store its effects on the scale the
    review rejected, under the decided label. A repaired file no decision accounts for is
    refused too, since nothing then says what scale its repair produced.
    """
    wanted = decision.repair if decision is not None else ""
    carried = metadata.acquisition_repair if metadata is not None else ""
    if wanted == carried:
        if decision is None or wanted not in bundle_module.COUNTED_REPAIRS:
            return ""
        lineage = metadata.acquisition_lineage if metadata is not None else None
        return repair_parameters_refusal(
            analysis_id, wanted, lineage.repair_parameters if lineage is not None else None,
            decision.n_cases, decision.n_controls, "release_policy.effect_scale_decisions",
        )
    if not carried:
        return (
            f"{analysis_id}: release_policy.effect_scale_decisions builds it from a source repaired by "
            f"{wanted}, but its Acquisition Manifest row carries no repair: acquire the repaired copy "
            "(pixi run repair-source) before it is resolved (ADR 0046 §9)"
        )
    return (
        f"{analysis_id}: its Acquisition Manifest row carries the repair {carried}, but "
        + (f"release_policy.effect_scale_decisions names {wanted}" if wanted
           else "no release_policy.effect_scale_decisions row names it")
        + ": the decision and the file must agree (ADR 0046 §9)"
    )


def repair_parameters_refusal(
    analysis_id: str, repair: str, recorded: Mapping[str, float] | None,
    n_cases: str, n_controls: str, where: str,
) -> str:
    """Why a ``repair`` copy that recorded `recorded` may not stand for these counts, or blank.

    A ``linear_0_1`` copy's factor is 1/(k(1-k)) and a ``neff_z_to_log_or`` copy checked its
    SEs against 4Nk(1-k), so a copy made with other counts would carry effects on another
    scale than the counts it is emitted with (GCST90029031's first copy: k 0.414, not 0.121).
    """
    if not recorded:
        return (
            f"{analysis_id}: its {repair} copy records no repair parameters, so nothing shows it was made "
            f"with the counts {n_cases} and {n_controls} ({where}): re-acquire it from its repair-source "
            "record (ADR 0046 §9)"
        )
    differs = bundle_module.repair_parameters_differences(repair, recorded, n_cases, n_controls)
    if differs is None:
        return f"{analysis_id}: {where} gives the {repair} copy no positive case and control counts to check"
    if not differs:
        return ""
    return (
        f"{analysis_id}: its {repair} copy was made with {'; '.join(differs)} as the counts "
        f"{n_cases} and {n_controls} give ({where}): repair it again from those counts (ADR 0046 §9)"
    )


def require_licences(config: CandidateConfiguration, studies: Sequence[str]) -> None:
    """Refuse, before anything is resolved, a study the collection's licence table has no row for (#647).

    ``studies`` are the rows the run takes: every ready study of a full generation, and only
    the roster's (each collection's share of it) for an Increment.
    """
    path = config.base.licences_path
    if path is None:
        return
    try:
        missing = [study for study in studies if licences.licence_for(path, study) is None]
    except (licences.LicenceTableError, OSError) as exc:
        raise CandidateError(f"source_collection.licences: {exc}") from exc
    if missing:
        raise CandidateError(
            f"{', '.join(missing[:10])}{' ...' if len(missing) > 10 else ''}: {len(missing)} studies have no row in "
            f"the licence table {path} (source_collection.licences). Refresh it with "
            "pixi run licences-refresh --add <ids>, review any README it flags, and rerun (#647)"
        )


def _licence(config: CandidateConfiguration, study: str) -> str:
    """The study's licence from the collection's licence table, or ``""`` when the release names none."""
    if config.base.licences_path is None:
        return ""
    found = licences.licence_for(config.base.licences_path, study)
    if found is None:
        raise CandidateError(f"{study}: no row in the licence table {config.base.licences_path} (#647)")
    return found.licence


def scale_verdict_required(config: CandidateConfiguration, *, adds_to_store: bool = False) -> bool:
    """Whether a new Analysis needs a scale verdict before it is resolved (ADR 0046 §9).

    A release that takes part in the scale review (it names ``effect_scale_decisions`` or
    ``effect_scale_screen``), a shared Hybrid, and any Increment (``adds_to_store``) do.
    """
    base = config.base
    return bool(adds_to_store or base.shared_hybrid or base.effect_scale_decisions_path is not None
                or base.effect_scale_screen_path is not None)


def undeclared_info_refusal(
    row: SourceInventoryRow, config: CandidateConfiguration, published: Mapping[str, tuple[str, str]],
) -> str:
    """Why ``row`` may not join a Store whose INFO floor its file's undeclared ``info`` column escapes, or ``""`` (#647).

    The floor reads only a declared score column, so without a declaration every row passes. A file the
    Store already admits keeps what it was admitted with, and one not on this host is another check's.
    """
    path = Path(row.data_file)
    if not float(config.info_score_threshold or 0) > 0 or published.get(row.analysis_id, ("",))[0] == row.sha256 \
            or not path.is_file():
        return ""
    with path.open("rb") as raw:
        zipped = raw.read(2) == b"\x1f\x8b"
    with (gzip.open if zipped else open)(path, "rb") as handle:
        if b"info" not in handle.readline().rstrip(b"\r\n").split(b"\t"):
            return ""
    return (f"{row.analysis_id}: its file has an `info` column and no imputation score declaration "
            "(release_policy.imputation_score_declarations), so the INFO floor would read none")


def scale_verdict_refusal(
    row: SourceInventoryRow, declared_scale: str, config: CandidateConfiguration,
    published: Mapping[str, tuple[str, str]],
) -> str:
    """Why ``row`` may not be resolved on ``declared_scale``, or ``""`` (ADR 0046 §9, #643 final review).

    It may when a row of the release's own, current ``effect_scale_decisions`` decides the scale it
    is resolved on, when it is still the file and scale a published Store Release took it from, or
    when ``effect-scale-screen`` measured a pass for this scale on these bytes
    (``release_policy.effect_scale_screen``, matched by sha256). The screen's ``measured_status`` is
    read, never its ``scale_status``: a decision the screen was given is no verdict of the file's.
    """
    analysis_id = row.analysis_id
    decision = config.effect_scale_decisions.get(analysis_id)
    if decision is not None and decision.declared_standardised:
        return declared_sd_refusal(row, decision, config)
    if decision is not None and decision.scale == declared_scale:
        return ""
    if published.get(analysis_id) == (row.sha256, declared_scale):
        return ""
    screened = config.effect_scale_screen.get(analysis_id)
    if screened is not None and screened.checksum == row.sha256 \
            and screened.declared_scale == declared_scale and screened.measured_status == "pass":
        return ""
    if screened is None:
        found = ("the release names no effect-scale screen (release_policy.effect_scale_screen)"
                 if config.base.effect_scale_screen_path is None else "the effect-scale screen has no row for it")
    elif screened.checksum != row.sha256:
        found = f"the screen read other bytes ({screened.checksum}), not {row.sha256}"
    elif screened.declared_scale != declared_scale:
        found = f"the screen tested {screened.declared_scale!r}, not {declared_scale!r}"
    else:
        found = f"the screen measured {screened.measured_status or '(blank)'!r}, not 'pass'"
    return (
        f"{analysis_id}: no scale verdict for its declared {declared_scale!r} before it is resolved: {found}, "
        "and no release_policy.effect_scale_decisions row decides it. Screen it, or record the reviewed "
        "scale (ADR 0046 §9)"
    )


#: The implied SD a source already per SD of the trait may show without its evidence stated: the
#: screen's own band for an implied SD that fits the SD its scale predicts (``LINEAR_RATIO``), here 1.
#: Inside it the SEs agree with SD units as closely as the screen asks of any scale; outside it they
#: say something else moved them (genomic control, a sample size per variant below the total) or
#: that the effects are not per SD, and only a reviewer who has read the evidence can tell which.
DECLARED_SD_BAND: tuple[float, float] = (0.9, 1.1)
#: How closely a stated ``implied_sd`` must agree with the screen's measurement: a value read off it
#: to two or three figures, not another file's.
DECLARED_SD_AGREEMENT = 0.01


def declared_sd_refusal(row: SourceInventoryRow, decision: Any, config: CandidateConfiguration) -> str:
    """Why ``row``, declared already per SD of the trait, may not be resolved so, or ``""`` (#647).

    Its effects are stored as the source gives them, so a wrong declaration is caught here, where it can
    be: the effect-scale screen must have measured the implied SD of these bytes. Inside
    `DECLARED_SD_BAND` that is enough; outside it the row must state the implied SD it accepts
    (``implied_sd``), agreeing with the screen's to `DECLARED_SD_AGREEMENT`, so a reviewer has seen it
    and a different file is reviewed again.
    """
    analysis_id = row.analysis_id
    screened = config.effect_scale_screen.get(analysis_id)
    where = "release_policy.effect_scale_decisions declares it already per SD of the trait (declared_standardised)"
    if screened is None or screened.checksum != row.sha256:
        found = ("the effect-scale screen has no row for it" if screened is None
                 else f"the screen read other bytes ({screened.checksum}), not {row.sha256}")
        return f"{analysis_id}: {where}, but {found}; screen these bytes, which a declaration is checked against"
    try:
        implied = float(screened.implied_sd)
    except ValueError:
        implied = math.nan
    if not (math.isfinite(implied) and implied > 0):
        return (f"{analysis_id}: {where}, but the effect-scale screen measured no implied SD for its bytes"
                + (f" ({screened.implied_sd!r})" if screened.implied_sd else "") + ", so the declaration cannot be checked")
    # The screen measures at the recorded total (it never reads sample_size_overrides); the SD a build
    # would divide by is under the total the run uses, and moves with its square root.
    recorded = _number_or_nan(row.sample_size)
    override = config.sample_size_overrides.get(analysis_id)
    total = _number_or_nan(override.sample_size) if override is not None else recorded
    if override is not None:
        if not (recorded > 0 and total > 0):
            return (f"{analysis_id}: {where}, but its recorded total {row.sample_size!r} or reviewed total "
                    f"{override.sample_size!r} is not a positive number, so the screen's implied SD cannot be "
                    "carried to the total the run uses")
        implied *= math.sqrt(total / recorded)
    shown = f"{implied:.4g}"
    at = f" at the total {total:g}" if override is not None else ""
    low, high = DECLARED_SD_BAND
    if low < implied < high:
        return ""
    if not decision.implied_sd:
        return (f"{analysis_id}: {where}, but its SEs give an implied SD {shown}{at}, outside "
                f"({low:g}, {high:g}): state the evidence that its effects are per SD despite that in the row's "
                "reason, and state it in implied_sd, the value the reviewer accepts (#647)")
    if abs(float(decision.implied_sd) / implied - 1) > DECLARED_SD_AGREEMENT:
        return (f"{analysis_id}: {where}; its row states implied_sd {decision.implied_sd}, but the screen measured "
                f"{shown} for its bytes{at}: review it again for these bytes (#647)")
    return ""


def _number_or_nan(cell: str) -> float:
    try:
        return float(cell)
    except ValueError:
        return math.nan


def sample_size_refusal(
    row: SourceInventoryRow, config: CandidateConfiguration, published: Mapping[str, tuple[str, str]],
) -> str:
    """Why ``row`` may not be resolved on its recorded total, or ``""`` (#647).

    The engine estimates the phenotype SD from the recorded ``sample_size``, whatever the file's
    ``n`` says. Where ``effect-scale-screen`` flagged this file's ``n`` against that total (its
    ``n_status``, for these bytes), a new Analysis waits for a reviewed row: a corrected total in
    ``release_policy.sample_size_overrides``, the file's ``n`` set aside in
    ``sample_size_column_exclusions``, or both found right for these bytes in
    ``sample_size_confirmations``. A screen row for these bytes with no ``n_status`` was made before
    the check, so it compared no ``n``: the Analysis waits for a current screen. An Analysis the
    Store holds is not judged again here.
    """
    analysis_id = row.analysis_id
    if published.get(analysis_id, ("",))[0] == row.sha256:
        return ""
    screened = config.effect_scale_screen.get(analysis_id)
    if screened is None or screened.checksum != row.sha256 or screened.n_status not in ("flag", ""):
        return ""
    confirmed = config.sample_size_confirmations.get(analysis_id)
    if analysis_id in config.sample_size_overrides or analysis_id in config.sample_size_column_exclusions \
            or (confirmed is not None and confirmed.source_sha256 == row.sha256):
        return ""
    if not screened.n_status:
        return (
            f"{analysis_id}: the effect-scale screen's row for its file predates the check of its n against its "
            "recorded total, so the screen is out of date: screen it again before it is resolved (#647)"
        )
    return (
        f"{analysis_id}: the effect-scale screen flags its file's n against its recorded total "
        f"({screened.n_reason or 'no reason given'}); it is held until release_policy.sample_size_overrides "
        "corrects the total, sample_size_column_exclusions sets the file's n aside, or "
        "sample_size_confirmations finds both right for these bytes (#647)"
    )


def original_effect_scale(analysis_id: str, resolved: Any, tier: Any, config: CandidateConfiguration) -> str:
    """The unit of the source's effects as ``analyses.tsv`` reports it (#647).

    A reviewed effect-scale decision's (its tier says it); else the Source Metadata Table's
    ``original_effect_scale``, when the collection carries that column; else the method tier's.
    """
    if analysis_id in config.effect_scale_decisions:
        return tier.original_effect_scale
    stated = getattr(resolved, "original_effect_scale", None)
    return tier.original_effect_scale if stated is None else stated


def original_unit_refusal(analysis_id: str, resolved: Any, config: CandidateConfiguration) -> str:
    """Why an Analysis cannot be resolved without the unit of its effects, else blank (#647).

    A collection whose Source Metadata Table carries ``original_effect_scale`` says each
    Analysis's unit; a blank one is not filled with the method tier's default, which would
    state a unit no source gave, so the Analysis is not resolved until a unit or a reviewed
    effect-scale decision is recorded.
    """
    if analysis_id in config.effect_scale_decisions or resolved is None:
        return ""
    if getattr(resolved, "original_effect_scale", None) == "":
        return (f"{analysis_id}: its source states no readable unit for its effects (original_effect_scale is "
                "blank), and no release_policy.effect_scale_decisions row decides it; the unit is never a "
                "default (#647)")
    return ""


def derive_resolver_manifest(
    rows: Sequence[SourceInventoryRow],
    config: CandidateConfiguration,
    metadata: Mapping[str, AnalysisMetadata],
    *,
    adds_to_store: bool = False,
    published: Mapping[str, tuple[str, str]] | None = None,
    refuse_unknown: bool = True,
) -> list[ResolverRow]:
    """Derive the canonical resolver manifest from the frozen exact paths.

    Every ready inventory row becomes exactly one manifest row. The method tier
    comes from ``defaults.by_study_design`` (a design with no tier is a
    preflight failure, so it cannot reach here), the source identity comes from
    the inventory's recorded ``data_file``/``sha256``/``data_bytes`` -- never
    reconstructed from an accession -- and the total N comes from the resolved
    metadata. ``data_file`` is used verbatim; nothing here opens it, but for the header
    line of a study new to a Store (:func:`undeclared_info_refusal`).

    Where :func:`scale_verdict_required`, a row with no scale verdict carries a refusal
    (:func:`scale_verdict_refusal`); ``published`` is ``analysis_id -> (sha256,
    stored_effect_scale)`` of what the destination Store admits, which needs none.
    ``refuse_unknown=False`` is for a caller that checked the tables against the whole inventory
    already and passes only some of its rows (``opengwas-legacy lacks``).
    """
    config = source_keyed_policy(rows, config, metadata, refuse_unknown=refuse_unknown)
    declarations = read_imputation_score_declarations(
        config.imputation_score_declarations,
        (row.analysis_id for row in rows),
        lambda: collection_analysis_ids(config.base.inventory_provenance_path),
    )
    gated = scale_verdict_required(config, adds_to_store=adds_to_store)
    manifest: list[ResolverRow] = []
    for row in rows:
        if not row.ready:
            continue
        tier = config.base.method_tiers.get(row.study_design)
        if tier is None:
            raise CandidateError(
                f"{row.analysis_id}: no declared method tier for study_design "
                f"{row.study_design!r}; preflight should have failed first"
            )
        if not row.data_file.strip():
            raise CandidateError(f"{row.analysis_id}: ready row has no data_file")
        if not row.sha256.strip():
            raise CandidateError(f"{row.analysis_id}: ready row has no sha256")
        resolved = metadata.get(row.analysis_id)
        refusal = decided_repair_refusal(
            row.analysis_id, config.effect_scale_decisions.get(row.analysis_id), resolved
        )
        tier = decided_tier(row.analysis_id, tier, config)
        if gated:
            refusal = refusal or scale_verdict_refusal(row, tier.stored_effect_scale, config, published or {})
            refusal = refusal or sample_size_refusal(row, config, published or {})
        refusal = refusal or original_unit_refusal(row.analysis_id, resolved, config)
        try:
            sample_size, _, _ = _case_counts_of(row.analysis_id, resolved, tier, config)
        except CandidateError as exc:
            # The fault is this Analysis's: refused when selected, and no other run stops (#647).
            sample_size, refusal = (resolved.sample_size if resolved else ""), refusal or str(exc)
        column, kind, provenance = declarations.get(row.analysis_id, ("", "", ""))
        if adds_to_store and not column:
            refusal = refusal or undeclared_info_refusal(row, config, published or {})
        fill = analysis_panel_fill(row, resolved)
        eaf_source = fill.eaf_source if fill is not None else ""
        declared_ancestry = ""
        maf_threshold = analysis_maf_threshold(row, config, resolved)
        if eaf_source == REFERENCE_PANEL_EAF_SOURCE:
            declared_ancestry = resolved.source_superpopulation if resolved else ""
            if not declared_ancestry:
                refusal = refusal or (
                    f"{row.analysis_id}: its frequencies are the LD panel's (#640), so its Assigned "
                    "Ancestry is its publication's, and the Source Metadata Table gives no "
                    "source_superpopulation (ADR 0046 §8, opengwasdb ADR 0123)"
                )
            # Only a file with no frequencies of its own takes the 1% floor; one `--fill-gaps`
            # completed keeps the ordinary floor (owner's decision, 27 December 2026; ADR 0046 §8).
            # A reviewed override may raise that floor, never lower it.
            floor = config.maf_threshold if fill.fill_gaps else PANEL_MAF_THRESHOLD
            if row.analysis_id not in config.maf_threshold_overrides:
                if not fill.fill_gaps:
                    maf_threshold = PANEL_MAF_THRESHOLD
            elif floor is not None and not float(maf_threshold) >= float(floor):
                refusal = refusal or (
                    f"{row.analysis_id}: release_policy.maf_threshold_overrides gives it a MAF floor of "
                    f"{maf_threshold}, below the {floor} its panel frequencies keep: a wholly filled file "
                    "keeps 1% and a partly filled one the ordinary floor (ADR 0046 §8)"
                )
        manifest.append(
            ResolverRow(
                analysis_id=row.analysis_id,
                source_file=row.data_file,
                source_reader_capability=config.reader_capability,
                stored_effect_scale=tier.stored_effect_scale,
                original_sd_method=_panel_sd_method(tier.original_sd_method, eaf_source),
                sample_size=sample_size,
                checksum=row.sha256,
                checksum_algorithm="sha256",
                size_bytes=row.data_bytes,
                source_genome_build=_or_default(
                    resolved.source_genome_build if resolved else "", config, "source_genome_build"
                ),
                info_score_threshold=config.info_score_threshold if column else "NaN",
                imputation_score_column=column,
                imputation_score_kind=kind,
                imputation_score_provenance=provenance,
                maf_threshold=maf_threshold,
                source_probe_id=resolved.source_probe_id if resolved else "",
                p_value_test=_p_value_test(row, config, resolved),
                eaf_source=eaf_source,
                assigned_ancestry=declared_ancestry,
                refusal=refusal,
            )
        )
    if not manifest:
        raise CandidateError("no ready Analysis was selected; refusing to emit an empty candidate")
    return manifest


def _p_value_test(
    row: SourceInventoryRow, config: CandidateConfiguration, metadata: AnalysisMetadata | None
) -> str:
    label = metadata.source_label if metadata else ""
    try:
        return declared_p_value_test(row.analysis_id, label, dict(config.p_value_tests))
    except ReviewedTableError as exc:
        raise CandidateError(str(exc)) from exc


def render_resolver_manifest(rows: Sequence[ResolverRow]) -> str:
    """Render the resolver manifest TSV, one row per ready selected Analysis.

    The panel columns are written only when an Analysis's frequencies are the LD panel's,
    so every other manifest is what it was. A row that may not be resolved refuses the whole
    manifest, every such row named."""
    refusals = [row.refusal for row in rows if row.refusal]
    if refusals:
        raise CandidateError("refusing to resolve:\n  - " + "\n  - ".join(refusals))
    panel = any(row.eaf_source for row in rows)
    return _render_tsv(
        RESOLVER_MANIFEST_COLUMNS + (PANEL_RESOLVER_COLUMNS if panel else ()),
        [row.as_dict() for row in rows],
    )


def _resolve_af_reference_specs(config: CandidateConfiguration) -> list[str]:
    """Render ``ancestry=path`` specs for each declared reference-AF resource.

    This release (issue #152) declares none, so the list is empty and the
    resolver's reference-MAF tier stays disabled; a future release that declares
    a fallback gets the flag without this module acquiring a reference path of
    its own.
    """
    specs: list[str] = []
    for ancestry, resource_id in config.base.effect_scale_reference_resources:
        resource = config.base.reference_resources.get(resource_id)
        if resource is None or not resource.location:
            continue
        specs.append(f"{ancestry}={resource.location}")
    return specs


def ancestry_reference_build(config: CandidateConfiguration) -> str:
    """The Ancestry Reference Panel's declared genome build, from its ``resource.yaml``.

    The resolver refuses to guess a build (opengwasdb#277), and so does this:
    a declaration that is missing, or that names no ``genome_build``, is refused.
    """
    path = config.ancestry_reference_declaration
    if path is None or not path.is_file():
        raise CandidateError(
            f"Reference Resource {config.base.ancestry_reference_resource_id!r} has no "
            f"declaration at {path}; the resolver needs its declared genome_build"
        )
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CandidateError(f"{path} is not valid YAML: {exc}") from exc
    build = document.get("genome_build") if isinstance(document, Mapping) else None
    if not isinstance(build, str) or not build.strip():
        raise CandidateError(
            f"{path} declares no genome_build; the resolver's --reference-build is the "
            "Ancestry Reference Panel's declared build and is never guessed"
        )
    return build


def column_map_binding(config: CandidateConfiguration) -> ColumnMapBinding | None:
    """The Column Map the release reads through, as ``build.yaml`` binds it, or ``None``.

    ``name`` and ``sha256`` are what OpenGWASDB records as
    ``resolution_config.column_map``, so they come from its own loader: a
    built-in's checksum is the file the pinned package ships, not a name. A
    carried map is bound by its file name, and must fit the bundle's grammar.
    """
    from opengwasdb.readers.column_map import ColumnMapError, load_column_map

    base = config.base
    if base.column_map_builtin is None and base.column_map_path is None:
        return None
    spec = base.column_map_builtin or str(base.column_map_path)
    try:
        loaded = load_column_map(spec)
    except ColumnMapError as exc:
        raise CandidateError(f"column_map: {exc}") from exc
    if base.column_map_path is None:
        return ColumnMapBinding(name=loaded.name, sha256=loaded.sha256)
    file = base.column_map_path.name
    if not is_valid_column_map_file(file):
        raise CandidateError(
            f"column_map.path {base.column_map_path}: the bundle carries it as "
            f"column_maps/{file}, which is not a valid Column Map file name"
        )
    return ColumnMapBinding(name=loaded.name, sha256=loaded.sha256, file=file)


def liftover_chain(config: CandidateConfiguration) -> tuple[str, str] | None:
    """The declared liftover chain's ``(location, sha256)``, or ``None`` when none is named.

    The chain is a declared Reference Resource (#292): its ``resource.yaml``
    states the file's ``sha256`` and the builds it lifts ``from`` and ``to``.
    This reads that declaration and nothing else -- a release's settings must
    compose on a host that holds no ``/data``, such as a CI runner -- so the
    ``sha256`` returned is the *declared* one and the file's own bytes are
    checked before resolution by :func:`verify_liftover_chain`. A chain that
    lifts to a build other than the Ancestry Reference Panel's is refused here:
    that is a declaration, not a file.
    """
    if config.base.liftover_chain_resource_id is None:
        return None
    resource_id = config.base.liftover_chain_resource_id
    path = config.liftover_chain_declaration
    if path is None or not path.is_file():
        raise CandidateError(
            f"Reference Resource {resource_id!r} has no declaration at {path}; the resolver "
            "needs its declared builds and sha256"
        )
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CandidateError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(document, Mapping):
        raise CandidateError(f"{path} is not a YAML mapping")
    missing = [
        key for key in ("from_genome_build", "to_genome_build", "sha256")
        if not isinstance(document.get(key), str) or not document[key].strip()
    ]
    if missing:
        raise CandidateError(f"{path} declares no {', '.join(missing)}")
    from opengwasdb.readers.column_map import normalise_build

    reference_build = ancestry_reference_build(config)
    if normalise_build(document["to_genome_build"]) != normalise_build(reference_build):
        raise CandidateError(
            f"Reference Resource {resource_id!r} lifts to {document['to_genome_build']}, but "
            f"the Ancestry Reference Panel is {reference_build}; the chain must lift to the "
            "reference build"
        )
    return config.base.reference_resources[resource_id].location, document["sha256"]


def verify_liftover_chain(config: CandidateConfiguration) -> None:
    """Refuse a declared liftover chain whose file is absent or is not the declared bytes.

    The resolver opens the chain, so the bytes must be the Reference Resource's
    declared ``sha256`` before a resolve starts. This is the only place the chain
    file is read (#292): composing the resolver's settings deliberately reads no
    host file, so a stale or absent chain -- on a CI runner that has no
    ``/data``, or a host whose chain was replaced -- stops the run here, by name.
    """
    chain = liftover_chain(config)
    if chain is None:
        return
    location, declared = chain
    resource_id = config.base.liftover_chain_resource_id
    if not Path(location).is_file():
        raise CandidateError(
            f"liftover chain {location} (Reference Resource {resource_id!r}) is not a file"
        )
    actual = sha256_file(Path(location))
    if actual != declared:
        raise CandidateError(
            f"liftover chain {location} has sha256 {actual}; Reference Resource {resource_id!r} "
            f"declares {declared}"
        )


def declared_setting_checksums(config: CandidateConfiguration) -> dict[str, str]:
    """The checksums a release's declarations state for files its resolver settings name.

    Only the liftover chain is declared this way (#292): its Reference Resource
    states the file's ``sha256``, so :func:`resolver_settings_digest` needs the
    declaration, and not the file, to compose a run's routing key.
    """
    chain = liftover_chain(config)
    return {chain[0]: chain[1]} if chain is not None else {}


def resolver_settings(config: CandidateConfiguration) -> list[str]:
    """The ``opengwasdb resolve-analyses`` flags that apply to every Analysis.

    Only registry facts and declared config values are composed: the declared
    ancestry reference and its fine-group map, the extraction panel, the
    Variant Reference axis, reference-AF resources and the declared gates and
    floors. Everything else is the resolver's own default. Per ADR 0023 the
    registry names a subcommand and passes flags through, and does not mirror a
    parameter schema. The manifest, the records directory and the worker count
    are a run's, not settings, and :func:`resolver_argv` adds them.
    """
    ancestry_resource = config.base.reference_resources.get(
        config.base.ancestry_reference_resource_id
    )
    if ancestry_resource is None:
        raise CandidateError(
            f"ancestry_assignment.reference_resource_id "
            f"{config.base.ancestry_reference_resource_id!r} is not a declared Reference Resource"
        )
    fine_group_map = dict(ancestry_resource.auxiliary_paths).get("fine_group_map")
    if not fine_group_map:
        raise CandidateError(
            f"Reference Resource {ancestry_resource.resource_id!r} declares no fine_group_map"
        )

    gates = _mapping(config.ancestry_block.get("gates"))
    settings: list[str] = [
        "--ancestry-reference",
        ancestry_resource.location,
        "--ancestry-groups",
        fine_group_map,
        "--reference-build",
        ancestry_reference_build(config),
    ]
    chain = liftover_chain(config)
    if chain is not None:
        settings.extend(["--chain-file", chain[0]])
    if config.base.column_map_builtin or config.base.column_map_path:
        settings.extend(
            ["--column-map", config.base.column_map_builtin or str(config.base.column_map_path)]
        )
    extraction_panel = config.ancestry_block.get("extraction_panel")
    if extraction_panel:
        settings.extend(["--extraction-panel", str(extraction_panel)])
    axis = resolver_variant_reference(config)
    if axis:
        settings.extend(["--variant-reference", axis])
    for spec in _resolve_af_reference_specs(config):
        settings.extend(["--af-reference", spec])
    settings.extend(
        [
            "--default-source-reader-capability",
            config.reader_capability,
            "--maf-floor",
            str(config.ancestry_block.get("maf_floor", 0.01)),
            "--tau",
            str(gates.get("tau", 0.50)),
            "--delta",
            str(gates.get("delta", 0.20)),
            "--n-min",
            str(gates.get("n_min", 5000)),
            "--residual-max",
            str(gates.get("residual_max", 0.06)),
        ]
    )
    return settings


def resolver_variant_reference(config: CandidateConfiguration) -> str | None:
    """The Variant Reference the resolver measures overlap against.

    The release's declared resolver's own (``resolver.variant-reference``, #557)
    when it names one, else the build's (``build.options.variant-reference``).
    """
    declared = config.base.resolver
    if declared is not None and declared.variant_reference:
        return declared.variant_reference
    axis = config.build_options.get("variant-reference")
    return str(axis) if axis else None


def resolver_executable(config: CandidateConfiguration) -> str:
    """The resolver a release runs: its declared one (#557), else the pinned engine on PATH."""
    declared = config.base.resolver
    return declared.executable if declared is not None and declared.executable else DEFAULT_RESOLVER_BIN


def resolver_argv(
    *,
    resolver_bin: str,
    manifest_path: Path,
    records_dir: Path,
    config: CandidateConfiguration,
    cores: int,
) -> list[str]:
    """Compose the exact ``opengwasdb resolve-analyses`` argv.

    The resolver always resumes: it reuses every record whose fingerprint still
    matches and re-resolves the rest (#284).
    """
    return [
        resolver_bin,
        RESOLVER_SUBCOMMAND,
        str(manifest_path),
        str(records_dir),
        *resolver_settings(config),
        "--n-workers",
        str(cores),
        "--resume",
    ]


#: Resolver flags whose value is a file the resolver reads, so the settings
#: digest binds the file's content and not only its path.
_RESOLVER_FILE_FLAGS: tuple[str, ...] = (
    "--ancestry-reference",
    "--ancestry-groups",
    "--extraction-panel",
    "--variant-reference",
    "--chain-file",
)


def _column_map_sha256(spec: str) -> str:
    from opengwasdb.readers.column_map import ColumnMapError, load_column_map

    try:
        return load_column_map(spec).sha256
    except ColumnMapError as exc:
        raise CandidateError(f"resolver setting --column-map {spec}: {exc}") from exc


def resolver_settings_digest(
    settings: Sequence[str],
    *,
    declared_checksums: Mapping[str, str] | None = None,
    tool_identity: tuple[str, str | None] | None = None,
) -> str:
    """The digest that routes a run to its checkpoint in the Resolution Area (#284).

    It covers the resolver settings that enter every record's fingerprint:
    :func:`resolver_settings` as passed, the content checksum of every file
    they name, and the installed resolver's identity. ``declared_checksums``
    replace the content checksum of the files it names with the checksum a
    release *declares* for them (:func:`declared_setting_checksums`), so
    composing the key reads no host file that is declared (#292). It is only a
    routing key -- the resolver checks each Analysis's full fingerprint on
    ``--resume`` -- so a setting it misses causes a re-resolve, never a wrong
    reuse. ``tool_identity`` is the resolver's (:func:`resolver_tool_identity`);
    without it, the installed engine's.
    """
    build = tool_identity if tool_identity is not None else _opengwasdb_tool_identity()
    return agreement.settings_digest(settings, _setting_file_checksums(settings, declared_checksums), build)


def resolution_settings_digest(
    settings: Sequence[str], *, declared_checksums: Mapping[str, str] | None = None
) -> str:
    """The settings digest proper (formula 2): the settings and the files they name, not the build.

    ADR 0045 §1 as amended by the owner on 27 December 2026: an Increment's settings must
    equal its bundle's exactly, while the engine build that resolves them is recorded beside
    them and may move only under a reviewed comparison (:func:`require_build_agreement`).
    """
    return agreement.settings_digest(settings, _setting_file_checksums(settings, declared_checksums))


def _setting_file_checksums(
    settings: Sequence[str], declared_checksums: Mapping[str, str] | None
) -> dict[str, str]:
    """The checksum of every file ``settings`` name: declared where declared, else read."""
    declared = dict(declared_checksums or {})
    files: dict[str, str] = {}
    for position, token in enumerate(settings[:-1]):
        value = settings[position + 1]
        if token in _RESOLVER_FILE_FLAGS:
            path = value
        elif token == "--af-reference":
            path = value.partition("=")[2]
        elif token == "--column-map":
            # A built-in's name is not a file: its checksum is the one the pinned
            # package ships, which OpenGWASDB's loader reports for both forms.
            files[f"column-map:{value}"] = _column_map_sha256(value)
            continue
        else:
            continue
        if path in declared:
            files[path] = declared[path]
            continue
        if not Path(path).is_file():
            raise CandidateError(
                f"resolver setting {token} names {path}, which is not a file; refusing "
                "to resolve against it"
            )
        files[path] = sha256_file(Path(path))
    return files


def release_checkpoint_digest(config: CandidateConfiguration) -> str:
    """The checkpoint a release's resolve routes to: its settings and its resolver's build.

    The full resolve and the Resolution Area import route by this, so records of one build
    never overwrite another's. It is formula 1 of the settings digest, the value every
    receipt written before 27 December 2026 stores as ``resolver.settings_digest``.
    """
    return resolver_settings_digest(
        resolver_settings(config),
        declared_checksums=declared_setting_checksums(config),
        tool_identity=resolver_tool_identity(config),
    )


def release_settings_digest(config: CandidateConfiguration) -> str:
    """A release's settings digest (formula 2, :func:`resolution_settings_digest`): no build."""
    return resolution_settings_digest(
        resolver_settings(config), declared_checksums=declared_setting_checksums(config)
    )


#: The formula a receipt's ``resolver.settings_digest`` is computed by (``manifest_generation.resolution_agreement``).
SETTINGS_FORMULA: int = agreement.SETTINGS_FORMULA
receipt_build = agreement.receipt_build


def receipt_checkpoint(receipt: Mapping[str, Any]) -> str:
    """The checkpoint a receipt's records were resolved into."""
    resolver = receipt.get("resolver") or {}
    return resolver.get("checkpoint_digest") or resolver["settings_digest"]


def receipt_settings_difference(receipt: Mapping[str, Any], config: CandidateConfiguration) -> str | None:
    """Why ``config``'s resolver settings are not exactly the ones ``receipt`` was resolved under, or ``None``.

    A receipt keeps the value it stored and is checked by its own formula: formula 1 with
    the build its contract records, so the settings compare whatever build resolves now.
    """
    resolver = receipt.get("resolver") or {}
    recorded = resolver.get("settings_digest")
    formula = resolver.get("settings_formula", 1)
    if formula == SETTINGS_FORMULA:
        current = release_settings_digest(config)
    elif formula == 1:
        current = resolver_settings_digest(
            resolver_settings(config),
            declared_checksums=declared_setting_checksums(config),
            tool_identity=receipt_build(receipt) or resolver_tool_identity(config),
        )
    else:
        return f"the receipt's settings_formula is {formula!r}, which this tool does not compute"
    if current == recorded:
        return None
    return f"the release config's resolver settings ({current}, formula {formula}) are not the ones " \
        f"it was resolved under ({recorded!r})"


PINNED_CONTRACT_KEYS = agreement.PINNED_CONTRACT_KEYS
_ABSENCE_IS_POLICY = agreement.ABSENCE_IS_POLICY
_pinned = agreement._pinned


def parent_policy_differences(
    receipt: Mapping[str, Any], analyses_tsv: Path, config: CandidateConfiguration
) -> list[str]:
    """Each admission setting in which ``config`` differs from what its bundle records, named.

    The bundle's receipt contract records the gates, floors, Quality Check thresholds and
    reference checksums (:data:`PINNED_CONTRACT_KEYS`); its ``analyses.tsv`` records the INFO
    floor each Analysis was admitted under. Configs that agree with each other but not with
    the bundle are refused: the bundle, not a config, holds the policy its rows met.
    """
    recorded = receipt.get("contract")
    recorded = recorded if isinstance(recorded, Mapping) else {}
    current = compute_resolution_contract(config)
    differences = [
        f"{key}: the bundle's receipt records {_pinned(key, recorded.get(key))!r}, this config gives "
        f"{_pinned(key, current.get(key))!r}"
        for key in PINNED_CONTRACT_KEYS
        if (key in recorded or key in _ABSENCE_IS_POLICY)
        and _pinned(key, recorded.get(key)) != _pinned(key, current.get(key))
    ]
    floors = set()
    with record_files.open_text(analyses_tsv) as handle:
        for row in csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE):
            value = (row.get("info_score_threshold") or "").strip()
            if value and value.lower() != "nan":
                floors.add(float(value))
    try:
        own = {float(config.info_score_threshold)}
    except ValueError:
        own = set()
    if floors and floors != own:
        differences.append(
            f"defaults.info_score_threshold: the bundle's rows were admitted at {sorted(floors)}, this config "
            f"gives {config.info_score_threshold}"
        )
    return differences


def require_build_agreement(
    recorded: tuple[str, str | None], current: tuple[str, str | None], *, what: str, path: Path | None = None,
    lists: tuple[str | None, str | None] | None = None,
) -> dict[str, Any] | None:
    """``None`` when the build is unchanged; else the reviewed comparison naming both builds as agreeing.

    Refuses, naming both builds, when no review in ``docs/data/reviewed-resolvers.json`` names them
    together (``manifest_generation.resolution_agreement.build_review``).
    """
    try:
        return agreement.build_review(recorded, current, what=what, path=path, lists=lists)
    except agreement.AgreementError as exc:
        raise CandidateError(str(exc)) from exc


# ---------------------------------------------------------------------------
# A shared Hybrid's policy, split from its Source Collections' own (ADR 0046 §2)
# ---------------------------------------------------------------------------

#: Resolver flags a Source Collection could set for itself. None yet: the Column Map is
#: shared, because the build reads every row with the parent's map (increment_plan reuses
#: its build arguments), so a collection whose map differs is refused until the builder
#: takes one per source. Converted legacy files are GWAS-SSF and need none of their own.
COLLECTION_RESOLVER_FLAGS: tuple[str, ...] = ()

#: The reviewed per-Analysis tables each Source Collection keeps for its own Analyses
#: (ADR 0046 §2): recorded for each collection by checksum, and free to differ.
COLLECTION_TABLES: tuple[str, ...] = (
    "imputation_score_declarations", "maf_filter_exempt_analyses",
    "effect_placeholder_exclusions", "p_value_tests", "sample_size_column_exclusions",
    "maf_threshold_overrides", "case_count_overrides", "not_imputed",
    "effect_scale_decisions", "hits_decisions", "reviewed_exclusions", "direction_checks",
    "effect_scale_screen", "ancestry_admissions", "sample_size_overrides", "sample_size_confirmations",
)
#: Collection tables newer than the receipts already published: recorded only where a release names
#: one, so the digest of a collection that names none is the one its receipts already carry.
RECORDED_WHEN_NAMED: tuple[str, ...] = ("ancestry_admissions", "sample_size_overrides", "sample_size_confirmations")


def _plain(value: Any) -> Any:
    """``value`` as JSON data: dataclasses and mappings as objects, sequences as lists, paths as text.

    A path inside this repository is written as its repository path, so a policy recorded
    in one checkout is the policy recomputed in another; its content is bound by checksum.
    """
    if is_dataclass(value) and not isinstance(value, type):
        return _plain(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, Path)) and Path(value).is_absolute() and Path(value).is_relative_to(REPO_ROOT):
        return str(Path(value).relative_to(REPO_ROOT))
    if isinstance(value, Path):
        return str(value)
    return value


def _digest(document: Any) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def shared_policy(config: CandidateConfiguration) -> dict[str, Any]:
    """A shared Hybrid's policy, setting by setting: what every Source Collection must share.

    ADR 0046 §1 and §2: the ancestry, the reference inputs, the resolver settings and the
    admission policy. Each resolver setting is named by its flag, with the content checksum
    of a file it names, as :func:`resolver_settings_digest` binds it, the Column Map
    included (:data:`COLLECTION_RESOLVER_FLAGS`). Not the resolver's build: that moves
    only under a reviewed comparison (:func:`require_build_agreement`). Then the Build
    Recipe shape, and the release policy that admits an
    Analysis: the Selection's super-population, the MAF and INFO floors, the Store
    Composition Rule, the Quality Check thresholds and the effect-scale evidence. The
    reviewed per-Analysis tables are each collection's (:func:`collection_policy`).
    """
    settings = resolver_settings(config)
    declared = declared_setting_checksums(config)
    policy: dict[str, Any] = {}
    for flag, value in zip(settings[::2], settings[1::2]):
        if flag in COLLECTION_RESOLVER_FLAGS:
            continue
        path = value.partition("=")[2] if flag == "--af-reference" else value
        if flag in _RESOLVER_FILE_FLAGS or flag == "--af-reference":
            entry: Any = [value, declared.get(path) or sha256_file(Path(path))]
        elif flag == "--column-map":
            entry = [value, _column_map_sha256(value)]
        else:
            entry = value
        policy.setdefault(f"resolver {flag}", []).append(_plain(entry))
    base = config.base
    policy |= {
        "access_posture": config.access_posture,
        "association_coverage": base.association_coverage,
        "build": _plain(base.build),
        "indexed_subsets": _plain(config.indexed_subsets),
        "completion": _plain(config.completion),
        "region_policy": _plain(base.region_policy),
        "region_policy.qc_panel": _plain(base.reference_resources.get(base.qc_panel_resource_id))
        if base.qc_panel_resource_id else None,
        "release_policy.selection_superpopulation": config.target_ancestry,
        "release_policy.store_composition.require_maf_filtered": config.require_maf_filtered,
        "release_policy.trust_source_ancestry_without_af": config.trust_source_ancestry_without_af,
        "release_policy.keep_unassigned_ancestry_as_warning": config.keep_unassigned_ancestry_as_warning,
        "release_policy.maf_filter_exempt_genotyping_technologies": list(
            config.maf_filter_exempt_genotyping_technologies
        ),
        "defaults.maf_threshold": config.maf_threshold,
        "defaults.info_score_threshold": config.info_score_threshold,
        "quality_checks": quality_checks.receipt_contract(config.quality_check_overrides),
        "effect_scale_validation": _plain(config.effect_scale_block),
        "effect_scale_validation.reference_resources": [
            [ancestry, resource_id, _plain(base.reference_resources.get(resource_id))]
            for ancestry, resource_id in base.effect_scale_reference_resources
        ],
        "trait_ontology_mapping": _plain(
            base.reference_resources.get(base.trait_ontology_mapping_resource_id)
        ),
    }
    return policy


def shared_hybrid_declaration(config: CandidateConfiguration) -> dict[str, str]:
    """``release.yaml``'s ``shared_hybrid``: the one ancestry, and the shared policy the Store pins (ADR 0046 §1, §2).

    ``generate-candidate --print-shared-declaration`` prints it, for a Store the owner declares
    shared after it was made: its receipt predates ``shared_policy_digest``, so this is the pin.
    """
    return {"ancestry": str(config.base.selection_superpopulation), "policy_digest": shared_policy_digest(config)}


def shared_policy_digest(config: CandidateConfiguration) -> str:
    """The digest of :func:`shared_policy`: equal for every Source Collection of one shared Hybrid."""
    return _digest(shared_policy(config))


def shared_policy_differences(
    bundle_config: CandidateConfiguration, other: CandidateConfiguration
) -> list[str]:
    """Each shared setting ``other`` declares differently from the bundle's own config, by name."""
    mine, theirs = shared_policy(bundle_config), shared_policy(other)
    return [
        f"{name}: the bundle's is {mine.get(name)!r}, {other.base.path.name}'s is {theirs.get(name)!r}"
        for name in sorted(set(mine) | set(theirs))
        if mine.get(name) != theirs.get(name)
    ]


def collection_policy_digest(config: CandidateConfiguration) -> str:
    """The digest of :func:`collection_policy`, which a shared Hybrid's Increment records per collection."""
    return _digest(collection_policy(config))


def collection_policy(config: CandidateConfiguration) -> dict[str, Any]:
    """What one Source Collection of a shared Hybrid declares for itself, recorded and free to differ.

    Its reviewed per-Analysis tables, by path and content checksum (``None`` where it
    declares none); its Column Map; its Analytical Metadata defaults and method tiers,
    which say how its own metadata reads. ADR 0046 §2.
    """
    base = config.base
    paths = {
        "imputation_score_declarations": base.imputation_score_declarations,
        "maf_filter_exempt_analyses": base.maf_filter_exempt_analyses_path,
        "effect_placeholder_exclusions": base.effect_placeholder_exclusions_path,
        "p_value_tests": base.p_value_tests_path,
        "sample_size_column_exclusions": base.sample_size_column_exclusions_path,
        "maf_threshold_overrides": base.maf_threshold_overrides_path,
        "case_count_overrides": base.case_count_overrides_path,
        "not_imputed": base.not_imputed_path,
        "effect_scale_decisions": base.effect_scale_decisions_path,
        "hits_decisions": base.hits_decisions_path,
        "reviewed_exclusions": base.reviewed_exclusions_path,
        "direction_checks": base.direction_checks_path,
        "effect_scale_screen": base.effect_scale_screen_path,
        "ancestry_admissions": base.ancestry_admissions_path,
        "sample_size_overrides": base.sample_size_overrides_path,
        "sample_size_confirmations": base.sample_size_confirmations_path,
    }
    column_map = column_map_binding(config)
    return _plain({
        "tables": {
            name: {"path": paths[name], "sha256": sha256_file(paths[name])} if paths[name] else None
            for name in COLLECTION_TABLES
            if paths[name] or name not in RECORDED_WHEN_NAMED
        },
        "column_map": column_map,
        "defaults": dict(sorted(config.defaults.items())),
        "method_tiers": base.method_tiers,
    })


# ---------------------------------------------------------------------------
# Resolver execution and record accounting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolverRun:
    """What one resolver invocation did, for the evidence log."""

    argv: list[str]
    returncode: int
    log_path: Path


#: Numerical libraries' thread pools. The resolver parallelises by worker
#: processes, so each worker gets one thread unless the operator set otherwise:
#: unlimited, 32 workers on the 224-core host ran ~190 threads each (#300).
RESOLVER_THREAD_VARIABLES: tuple[str, ...] = (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
)


def resolver_environment(environ: Mapping[str, str] = os.environ) -> dict[str, str]:
    """The resolver subprocess's environment: ``environ``, one thread per worker by default."""
    return {**{name: "1" for name in RESOLVER_THREAD_VARIABLES}, **environ}


def run_resolver(
    argv: Sequence[str], *, cwd: Path, log_path: Path, pass_fds: Sequence[int] = ()
) -> ResolverRun:
    """Run the resolver subprocess, writing its output to a durable log.

    The registry does not parse the resolver's stdout for accounting: the
    accounting comes from the records and ``index.json``, which are the
    resolver's declared contract. The raw output goes straight to the log, so
    a failure is auditable without re-running it, and the resolver never
    writes into a pipe that dies with this process. ``pass_fds`` hands it
    descriptors to hold, such as the Resolution Area's lock. It runs with
    :func:`resolver_environment`.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        completed = subprocess.run(
            list(argv),
            cwd=str(cwd),
            stdout=log,
            stderr=subprocess.STDOUT,
            pass_fds=tuple(pass_fds),
            env=resolver_environment(),
            check=False,
        )
    return ResolverRun(argv=list(argv), returncode=completed.returncode, log_path=log_path)


def recompute_fingerprint_digest(fingerprints: Mapping[str, Any]) -> str:
    """Recompute the resolver's canonical fingerprint digest over a record.

    This mirrors ``opengwasdb.build.resolve_manifest.compute_fingerprint_digest``:
    a SHA-256 over the JSON of the fingerprint mapping with the digest itself
    removed, sorted keys and compact separators. Recomputing it here is not
    duplicating the resolver's statistics -- it is the registry checking that the
    bytes it is about to freeze are the bytes the resolver wrote.
    """
    clean = {key: value for key, value in fingerprints.items() if key != "fingerprint_digest"}
    payload = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _expected_resolution_fields(row: ResolverRow) -> dict[str, Any]:
    return {
        "source_file": row.source_file,
        "source_recorded_sha256": row.checksum or None,
        "source_recorded_bytes": int(row.size_bytes) if row.size_bytes else None,
        "stored_effect_scale": row.stored_effect_scale,
        "original_sd_method": row.original_sd_method,
        "source_reader_capability": row.source_reader_capability,
        "sample_size": float(row.sample_size) if row.sample_size else None,
        "p_value_test": row.p_value_test,
    }


#: Resolver fingerprint keys recorded at the mapping's top level.
_FINGERPRINT_TOP_LEVEL_KEYS: tuple[str, ...] = (
    "source_file",
    "source_recorded_sha256",
    "source_recorded_bytes",
)

#: Resolver fingerprint keys recorded inside ``resolution_config``.
_FINGERPRINT_CONFIG_KEYS: tuple[str, ...] = (
    "stored_effect_scale",
    "original_sd_method",
    "source_reader_capability",
    "sample_size",
    # Bound since opengwasdb 0.14.0 (ADR 0085). A record without it was resolved
    # by an engine that ignored the declaration, so it cannot be frozen.
    "p_value_test",
)


def account_records(
    manifest_rows: Sequence[ResolverRow],
    records_dir: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Account one resolver run's output against the manifest it resolved.

    ``records_dir`` is the directory the resolver wrote: its ``index.json`` must
    describe exactly this manifest, and it must hold one record per manifest row.
    Returns ``(records, failures)`` where ``records`` is in manifest order and
    ``failures`` lists every way the records are missing, duplicated or
    incompatible with the pinned record schema. This is the resolver's own
    contract, checked without reference to the resolution receipt.

    The directory is a Source Collection's checkpoint, shared by every Selection
    (#284), so a record there for an Analysis outside this manifest belongs to
    another Selection and is not a failure. What a candidate was decided from is
    what its resolution receipt names, and :func:`verify_records` refuses a
    receipt that names any record outside the manifest.
    """
    failures = _duplicate_manifest_ids(manifest_rows)
    index_failures, index_usable = _account_index(manifest_rows, records_dir / "index.json")
    failures.extend(index_failures)
    if not index_usable:
        return [], failures
    records: list[dict[str, Any]] = []
    for row in manifest_rows:
        record, row_failures = _account_record(row, records_dir / f"{row.analysis_id}.json")
        failures.extend(row_failures)
        if record is not None:
            records.append(record)
    return records, failures


def verify_records(
    manifest_rows: Sequence[ResolverRow],
    *,
    config: CandidateConfiguration,
    manifest_path: Path,
    receipt_path: Path,
    index_path: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Account the records a receipt names *and* prove they are current.

    The resolution receipt names, per Analysis, the kept Resolution Record the
    candidate is decided from: its fingerprint digest and its checksum in the
    Source Collection's Resolution Area (#284). This reads exactly those
    records, requires each to be byte-for-byte the record the receipt bound, and
    accounts each against its manifest row as :func:`account_records` does for
    a fresh run. ``index_path`` is the run's copy of the resolver's index.

    A record's own fingerprint digest only proves it is internally consistent.
    A record set produced under different gates, ancestry reference/group map,
    extraction panel, reference-AF resources or tool revision is still
    internally consistent, so this function also recomputes the current
    resolution contract and requires the receipt to match it. Any failure means
    the candidate is not emitted: a partial, stale or extra-contract record set
    is exactly the silently-wrong bundle this repository exists to prevent.
    """
    failures = _duplicate_manifest_ids(manifest_rows)
    failures.extend(_account_index(manifest_rows, index_path)[0])
    try:
        receipt = read_resolution_receipt(receipt_path)
        area = ResolutionArea.from_receipt(receipt["resolution_area"])
    except (CandidateError, ResolutionAreaError) as exc:
        return [], failures + [str(exc)]
    kept, parse_failures = parse_receipt_records(manifest_rows, receipt["records"])
    failures.extend(parse_failures)
    failures.extend(_index_identity_failures(index_path, receipt))
    try:
        binding = column_map_binding(config)
    except CandidateError as exc:
        failures.append(str(exc))
        binding = _NOT_CHECKED
    records, record_failures = account_kept_records(
        manifest_rows, area, kept, column_map=binding
    )
    failures.extend(record_failures)
    failures.extend(
        _verify_receipt(
            manifest_rows=manifest_rows,
            records=records,
            kept=kept,
            receipt=receipt,
            config=config,
            manifest_path=manifest_path,
            receipt_path=receipt_path,
        )
    )
    return records, failures


def _index_identity_failures(index_path: Path, receipt: Mapping[str, Any]) -> list[str]:
    """The run's index must name the engine the receipt bound (#557 review).

    Render reads the index's version and commit for provenance, so an index
    whose ``opengwasdb_version`` or ``opengwasdb_git_hash`` differs from the
    receipt's resolver block or contract is refused, not reported.
    """
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []  # _account_index reported it.
    if not isinstance(index, Mapping):
        return []
    resolver = receipt.get("resolver") if isinstance(receipt.get("resolver"), Mapping) else {}
    contract = receipt.get("contract") if isinstance(receipt.get("contract"), Mapping) else {}
    expected = {
        "opengwasdb_version": {resolver.get("opengwasdb_version"), contract.get("opengwasdb_version")},
        "opengwasdb_git_hash": {resolver.get("opengwasdb_git_hash")}
        | ({contract["opengwasdb_commit"]} if contract.get("opengwasdb_commit") else set()),
    }
    failures = []
    for key, wanted in expected.items():
        if len(wanted) != 1 or index.get(key) not in wanted:
            failures.append(
                f"resolver index {index_path} reports {key} {index.get(key)!r}, but the resolution "
                f"receipt bound {sorted(map(str, wanted))}; the index is not the run's"
            )
    return failures


def parse_receipt_records(
    manifest_rows: Sequence[ResolverRow], named: Any
) -> tuple[dict[str, KeptRecord], list[str]]:
    """Parse a receipt's ``records`` into one :class:`KeptRecord` per Analysis."""
    if not isinstance(named, Mapping):
        return {}, ["the resolution receipt's records is not a mapping"]
    failures: list[str] = []
    expected = {row.analysis_id for row in manifest_rows}
    outside = [str(analysis_id) for analysis_id in named if analysis_id not in expected]
    if outside:
        failures.append(
            f"the resolution receipt names {len(outside)} record(s) for Analyses outside "
            f"this Selection's manifest: {', '.join(outside[:10])}"
        )
    kept: dict[str, KeptRecord] = {}
    for row in manifest_rows:
        if row.analysis_id not in named:
            failures.append(
                f"{row.analysis_id}: the resolution receipt names no Resolution Record for "
                "this Analysis; re-run resolution"
            )
            continue
        try:
            kept[row.analysis_id] = KeptRecord.from_receipt_entry(
                row.analysis_id, named[row.analysis_id]
            )
        except ResolutionAreaError as exc:
            failures.append(str(exc))
    return kept, failures


def account_kept_records(
    manifest_rows: Sequence[ResolverRow],
    area: ResolutionArea,
    kept: Mapping[str, KeptRecord],
    *,
    column_map: ColumnMapBinding | None | object = _NOT_CHECKED,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Read and account the kept Resolution Records a receipt names, in manifest order.

    ``column_map`` is the binding the bundle will carry (``None``: it binds
    none); left out, the records' Column Map is not compared.
    """
    failures: list[str] = []
    records: list[dict[str, Any]] = []
    for row in manifest_rows:
        record_ref = kept.get(row.analysis_id)
        if record_ref is None:
            continue  # parse_receipt_records already reported this.
        try:
            data = area.read_kept(record_ref)
        except ResolutionAreaError as exc:
            failures.append(str(exc))
            continue
        record, row_failures = _account_record(
            row, area.record_path(record_ref), data, column_map=column_map
        )
        failures.extend(row_failures)
        if record is not None:
            records.append(record)
    return records, failures


def _duplicate_manifest_ids(manifest_rows: Sequence[ResolverRow]) -> list[str]:
    expected_ids = [row.analysis_id for row in manifest_rows]
    duplicate_ids = sorted({aid for aid in expected_ids if expected_ids.count(aid) > 1})
    if duplicate_ids:
        return [f"resolver manifest has duplicate analysis_id: {', '.join(duplicate_ids)}"]
    return []


def _account_index(
    manifest_rows: Sequence[ResolverRow], index_path: Path
) -> tuple[list[str], bool]:
    """Check a resolver ``index.json`` describes exactly this manifest.

    Returns ``(failures, usable)``; ``usable`` is false when the index is
    missing or unreadable, so there is nothing to account against.
    """
    failures: list[str] = []
    expected_ids = [row.analysis_id for row in manifest_rows]
    if not index_path.is_file():
        return [f"resolver index is missing: {index_path}"], False
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"resolver index {index_path} is not valid JSON: {exc}"], False
    if not isinstance(index, Mapping):
        return [f"resolver index {index_path} is not a JSON mapping"], False
    index_schema_version = index.get("record_schema_version")
    if index_schema_version != SUPPORTED_RECORD_SCHEMA_VERSION:
        failures.append(
            f"resolver index {index_path} declares record_schema_version "
            f"{index_schema_version!r}; this registry accepts only "
            f"{SUPPORTED_RECORD_SCHEMA_VERSION}"
        )

    recorded = index.get("analyses")
    if not isinstance(recorded, list):
        failures.append(f"resolver index {index_path} has no 'analyses' list")
        return failures, False
    index_ids = [str(entry.get("analysis_id", "")) for entry in recorded if isinstance(entry, dict)]
    if index_ids != expected_ids:
        failures.append(
            f"resolver index records {len(index_ids)} Analyses but the manifest resolved "
            f"{len(expected_ids)}; order/identity differs "
            f"(first mismatch: {_first_mismatch(index_ids, expected_ids)})"
        )
    if index.get("n_total") != len(expected_ids):
        failures.append(
            f"resolver index n_total {index.get('n_total')!r} does not match the "
            f"{len(expected_ids)} manifest rows"
        )
    duplicate_index_ids = sorted({aid for aid in index_ids if index_ids.count(aid) > 1})
    if duplicate_index_ids:
        failures.append(f"resolver index has duplicate analysis_id: {', '.join(duplicate_index_ids)}")
    return failures, True


def _account_record(
    row: ResolverRow,
    record_path: Path,
    data: bytes | None = None,
    *,
    column_map: ColumnMapBinding | None | object = _NOT_CHECKED,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Read one resolver record and check it against its manifest row.

    ``data`` is the record's bytes when the caller has already read them.
    Returns the record, or ``None`` when it cannot be used at all.
    """
    if data is None:
        if not record_path.is_file():
            return None, [f"{row.analysis_id}: resolver record is missing ({record_path})"]
        data = record_path.read_bytes()
    try:
        record = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"{row.analysis_id}: resolver record is not valid JSON: {exc}"]
    if not isinstance(record, Mapping):
        return None, [f"{row.analysis_id}: resolver record is not a JSON mapping"]
    record_schema_version = record.get("record_schema_version")
    if record_schema_version != SUPPORTED_RECORD_SCHEMA_VERSION:
        return None, [
            f"{row.analysis_id}: resolver record declares record_schema_version "
            f"{record_schema_version!r}; this registry accepts only "
            f"{SUPPORTED_RECORD_SCHEMA_VERSION}"
        ]
    if record.get("analysis_id") != row.analysis_id:
        return None, [
            f"{row.analysis_id}: resolver record names analysis_id "
            f"{record.get('analysis_id')!r}"
        ]
    status = record.get("status")
    if status not in _RESOLVER_RECORD_STATUSES:
        return None, [f"{row.analysis_id}: resolver record has unexpected status {status!r}"]
    return dict(record), _verify_fingerprints(row, record, column_map=column_map)


def _first_mismatch(actual: Sequence[str], expected: Sequence[str]) -> str:
    for left, right in zip(actual, expected):
        if left != right:
            return f"{left!r} != {right!r}"
    return f"length {len(actual)} != {len(expected)}"


def _verify_fingerprints(
    row: ResolverRow,
    record: Mapping[str, Any],
    *,
    column_map: ColumnMapBinding | None | object = _NOT_CHECKED,
) -> list[str]:
    """Check a record's current source identity and tier against the manifest row.

    A record whose recorded source checksum, size, file, tier or reader
    capability no longer matches the manifest was produced against a different
    input than the one being finalised. With ``--resume`` the resolver re-runs
    such records; if one survives to here it is stale, and a stale record must
    fail finalisation rather than be frozen into a candidate. The resolver's
    fingerprint also records the source file's current size and mtime, so a
    source replaced after the resolve is caught here too.

    ``column_map`` is the binding the bundle will carry (#292): a mapped
    record's ``resolution_config.column_map`` must equal its fingerprint, and
    a release that binds none must see none, so a record made under a map is
    never frozen into a bundle that does not carry it.
    """
    failures: list[str] = []
    fingerprints = record.get("fingerprints")
    if not isinstance(fingerprints, Mapping):
        return [f"{row.analysis_id}: resolver record has no fingerprints mapping"]
    digest = fingerprints.get("fingerprint_digest")
    if digest != recompute_fingerprint_digest(fingerprints):
        failures.append(
            f"{row.analysis_id}: resolver fingerprint digest does not match its own "
            "fingerprint inputs (record was edited or is stale)"
        )
    expected = _expected_resolution_fields(row)
    for key in _FINGERPRINT_TOP_LEVEL_KEYS:
        actual = fingerprints.get(key)
        if actual != expected[key]:
            failures.append(
                f"{row.analysis_id}: resolver fingerprint {key} is {actual!r}, "
                f"expected {expected[key]!r}"
            )
    resolution_config = fingerprints.get("resolution_config")
    if not isinstance(resolution_config, Mapping):
        failures.append(f"{row.analysis_id}: resolver fingerprint has no resolution_config")
    else:
        for key in _FINGERPRINT_CONFIG_KEYS:
            if resolution_config.get(key) != expected[key]:
                failures.append(
                    f"{row.analysis_id}: resolver resolution_config.{key} is "
                    f"{resolution_config.get(key)!r}, expected {expected[key]!r}"
                )
        if column_map is not _NOT_CHECKED:
            wanted_map = column_map.fingerprint() if column_map is not None else None  # type: ignore[union-attr]
            if resolution_config.get("column_map") != wanted_map:
                failures.append(
                    f"{row.analysis_id}: resolver resolution_config.column_map is "
                    f"{resolution_config.get('column_map')!r}, expected {wanted_map!r}"
                )
    # A declared score must be included in the resolver's own fingerprint.
    # Legacy/no-declaration records predate these keys and remain compatible.
    if row.imputation_score_column:
        if isinstance(resolution_config, Mapping):
            for key in ("info_score_threshold",) + SCORE_DECLARATION_COLUMNS[1:]:
                wanted = (
                    float(row.info_score_threshold)
                    if key == "info_score_threshold" else getattr(row, key)
                )
                if resolution_config.get(key) != wanted:
                    failures.append(
                        f"{row.analysis_id}: resolver resolution_config.{key} is "
                        f"{resolution_config.get(key)!r}, expected {wanted!r}"
                    )
    # A numeric MAF request must be bound by the resolver's own fingerprint, so
    # a record resolved without MAF filtering cannot be frozen as if it had it.
    # A no-MAF-filter (literal NaN) row binds no key, as for an undeclared score.
    if row.maf_threshold not in ("", "NaN") and isinstance(resolution_config, Mapping):
        wanted_maf = float(row.maf_threshold)
        if resolution_config.get("maf_threshold") != wanted_maf:
            failures.append(
                f"{row.analysis_id}: resolver resolution_config.maf_threshold is "
                f"{resolution_config.get('maf_threshold')!r}, expected {wanted_maf!r}"
            )
    # A record of the LD panel's frequencies binds that, and the ancestry it declared
    # (opengwasdb ADR 0123); every other record binds neither, so its digest is unchanged.
    if isinstance(resolution_config, Mapping):
        wanted_panel = (
            {"eaf_source": row.eaf_source, "declared_ancestry": row.assigned_ancestry or None}
            if row.eaf_source else {"eaf_source": None, "declared_ancestry": None}
        )
        for key, wanted in wanted_panel.items():
            if resolution_config.get(key) != wanted:
                failures.append(
                    f"{row.analysis_id}: resolver resolution_config.{key} is "
                    f"{resolution_config.get(key)!r}, expected {wanted!r}"
                )
    # A BESD record binds its probe: the file set is shared, so which of its
    # Analyses a record is for is part of its identity (#291).
    if row.source_probe_id and isinstance(resolution_config, Mapping):
        if resolution_config.get("source_probe_id") != row.source_probe_id:
            failures.append(
                f"{row.analysis_id}: resolver resolution_config.source_probe_id is "
                f"{resolution_config.get('source_probe_id')!r}, expected {row.source_probe_id!r}"
            )
    failures.extend(_verify_source_file_unchanged(row, fingerprints))
    return failures


def _stat_problems(
    analysis_id: str, what: str, path: Path, recorded_bytes: Any, recorded_mtime_ns: Any
) -> list[str]:
    """Why ``path`` is no longer the size and mtime a resolver record was produced against.

    ``what`` names it in the diagnostics ("source file", "source member x.esi").
    """
    try:
        stat = path.stat()
    except OSError:
        return [
            f"{analysis_id}: {what} for the resolver record cannot be inspected: {path}"
        ]
    failures: list[str] = []
    if recorded_bytes != stat.st_size:
        failures.append(
            f"{analysis_id}: {what} size is {stat.st_size} but the resolver "
            f"record was produced against {recorded_bytes!r}; re-run resolution"
        )
    if recorded_mtime_ns != stat.st_mtime_ns:
        failures.append(
            f"{analysis_id}: {what} mtime is {stat.st_mtime_ns} but the "
            f"resolver record was produced against {recorded_mtime_ns!r}; re-run resolution"
        )
    return failures


def _verify_source_file_unchanged(
    row: ResolverRow, fingerprints: Mapping[str, Any]
) -> list[str]:
    """Require the source file to still match the size/mtime the resolver recorded."""
    if row.source_probe_id:
        return _verify_member_files_unchanged(row, fingerprints)
    return _stat_problems(
        row.analysis_id, "source file", Path(row.source_file),
        fingerprints.get("source_file_bytes"), fingerprints.get("source_file_mtime_ns"),
    )


def _verify_member_files_unchanged(
    row: ResolverRow, fingerprints: Mapping[str, Any]
) -> list[str]:
    """Require each member of a BESD file set to match the size/mtime the resolver recorded.

    A BESD ``source_file`` is the prefix of three files, not a file, so the
    record binds ``source_member_files`` -- each member's size and mtime -- and
    that is what is held against the files as they are now (#291).
    """
    recorded = fingerprints.get("source_member_files")
    if not isinstance(recorded, Mapping):
        return [f"{row.analysis_id}: resolver record has no source_member_files for {row.source_file}"]
    failures: list[str] = []
    for suffix in BESD_MEMBERS:
        member = Path(f"{row.source_file}{suffix}")
        was = recorded.get(suffix)
        if not isinstance(was, Mapping):
            failures.append(f"{row.analysis_id}: resolver record has no {suffix} in source_member_files")
            continue
        failures.extend(_stat_problems(
            row.analysis_id, f"source member {member.name}", member,
            was.get("bytes"), was.get("mtime_ns"),
        ))
    return failures


# ---------------------------------------------------------------------------
# Resolution receipt
# ---------------------------------------------------------------------------
#
# The hole the receipt closes: a record's own fingerprint digest only says the
# record is *internally* consistent. A record produced under different gates, a
# different ancestry reference or fine-group map, a different extraction panel,
# different reference-AF resources, a different evidence bound or a different
# tool revision is still internally consistent, so a standalone verify/emit that
# only recomputed that self-digest would freeze a stale Analysis into a
# candidate. After every successful resolver invocation the registry therefore
# persists a resolution receipt: the resolver manifest's checksum, the
# registry-recomputable slice of the resolution contract, the tool identity the
# resolver reported, and every analysis_id bound to the kept Resolution Record
# it was decided from -- fingerprint digest and record checksum, in the Source
# Collection's resolution area (#284). Standalone verify/emit recompute the
# contract from the current config, references and installed tool and require
# it to equal the receipt, and read exactly the records it names; they never
# re-derive the resolver's statistics.


def sha256_file(path: Path) -> str:
    """SHA-256 hex digest of a file, streamed so a genome-scale reference fits.

    One run hashes each reference for its settings digest, the contract it
    binds and the contract it verifies, so a digest is remembered for the
    process. This is an integrity boundary, so it is remembered only where it
    can never answer for bytes the file no longer holds (#282 review): keyed by
    the file's identity, size, mtime and ctime -- any write changes ctime, and
    ``utime`` cannot restore it -- and never for a file that changed while it
    was read, or whose ctime has not settled. A kernel stamps times at its
    clock's tick, so a second write within a tick of the first keeps its ctime.
    """
    path = Path(path)
    started_ns = time.time_ns()
    identity = _file_identity(path)
    cached = _SHA256_BY_FILE_IDENTITY.get(identity)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    if _file_identity(path) == identity and identity[-1] < started_ns - _DIGEST_SETTLE_NS:
        _SHA256_BY_FILE_IDENTITY[identity] = digest.hexdigest()
    return digest.hexdigest()


def _file_identity(path: Path) -> tuple[str, int, int, int, int, int]:
    stat = path.stat()
    return (
        str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
    )


#: How old a file's ctime must be before its digest is remembered: coarser than
#: the timestamp granularity of the filesystems generation runs on (XFS stamps
#: at the kernel's tick, a millisecond here).
_DIGEST_SETTLE_NS: int = 1_000_000_000

_SHA256_BY_FILE_IDENTITY: dict[tuple[str, int, int, int, int, int], str] = {}


def _opengwasdb_tool_identity() -> tuple[str, str | None]:
    """The installed OpenGWASDB version and resolver-module content fingerprint.

    The distribution version is read from installed metadata; the resolver
    implementation's identity is the SHA-256 of
    ``opengwasdb/build/resolve_manifest.py``. The module content, not the
    enclosing repository's ``HEAD``, is the meaningful tool identity here: a
    wheel installed inside this repository would otherwise report this
    repository's revision as ``git rev-parse HEAD`` does, so a commit of an
    unrelated registry file would spuriously invalidate every receipt. A pin
    bump, or an in-place edit of the resolver, changes the module digest and
    makes the receipt stale, which is what the receipt must detect.
    """
    version = ""
    try:
        from importlib.metadata import version as distribution_version

        version = distribution_version("opengwasdb")
    except Exception:
        version = ""
    resolver_sha256: str | None = None
    try:
        from opengwasdb.build import resolve_manifest

        resolver_sha256 = sha256_file(Path(resolve_manifest.__file__))
    except Exception:
        resolver_sha256 = None
    return version, resolver_sha256


def resolver_tool_identity(config: CandidateConfiguration) -> tuple[str, str | None]:
    """The version and resolver-module digest of the resolver a release runs.

    The installed engine's (:func:`_opengwasdb_tool_identity`), unless the
    release config declares its resolver (#557); then that executable's own
    install's, read from its files, never the current interpreter's.
    """
    declared = config.base.resolver
    if declared is None or declared.executable is None:
        return _opengwasdb_tool_identity()
    return _declared_resolver_identity(declared)


def _declared_resolver_identity(declared: DeclaredResolver) -> tuple[str, str]:
    """A declared resolver's version and resolve_manifest.py digest.

    The install is the declared executable's own directory's parent, taken as
    written, never a symlink's target. Refuses an executable that is absent; a
    launcher that resolves outside that install; a launcher whose shebang
    interpreter is not in the install's ``bin/`` or is not an executable file;
    and an install that records another commit. The identity is read from the
    install's files, so they must be the ones the launcher runs.
    """
    launcher = Path(declared.executable)
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise CandidateError(f"resolver.executable {declared.executable} is not an executable file")
    prefix = launcher.absolute().parents[1]
    if not launcher.resolve().is_relative_to(prefix.resolve()):
        raise CandidateError(
            f"resolver.executable {declared.executable} resolves to {launcher.resolve()}, which "
            f"leaves the install {prefix}"
        )
    with launcher.open("rb") as handle:
        first = handle.readline(4096).decode("utf-8", "replace").strip()
    interpreter = first[2:].split()[0] if first.startswith("#!") and first[2:].split() else ""
    if not interpreter or Path(interpreter).parent.resolve() != (prefix / "bin").resolve():
        raise CandidateError(
            f"resolver.executable {declared.executable} is not a launcher of the install {prefix}: "
            f"it runs {interpreter or 'no interpreter'!r}, not one in {prefix / 'bin'}"
        )
    if not Path(interpreter).is_file() or not os.access(interpreter, os.X_OK):
        raise CandidateError(
            f"resolver.executable {declared.executable}'s interpreter {interpreter} "
            "is not an executable file"
        )
    identity = engine.identify(declared.executable)
    if identity.commit != declared.commit:
        raise CandidateError(
            f"resolver.executable {declared.executable}'s install records commit "
            f"{identity.commit!r}, not the declared {declared.commit}; a release resolves only "
            "with the resolver it declares"
        )
    if identity.version == engine.UNAVAILABLE:
        raise CandidateError(
            f"resolver.executable {declared.executable}'s install records no opengwasdb version"
        )
    modules = {
        found.resolve()
        for found in prefix.glob("lib/python*/site-packages/opengwasdb/build/resolve_manifest.py")
    }
    if len(modules) != 1:
        raise CandidateError(
            f"resolver.executable {declared.executable}'s install {prefix} holds "
            f"{len(modules)} opengwasdb/build/resolve_manifest.py, not exactly one: its resolver "
            "cannot be identified"
        )
    return identity.version, sha256_file(modules.pop())


@dataclass(frozen=True)
class RowDecisionTable:
    """A reviewed table that decides one Analysis's row, as a receipt's contract records it (#643, #647).

    ``rows`` gives ``analysis_id -> entry`` as plain data, or ``None`` when the release names no such
    table. ``always``: every receipt since #643 records it, so a receipt that lacks it predates
    that and cannot be compared; otherwise it is recorded only where a release names one, and a
    receipt without it was made under no such row.
    """

    label: str
    rows: Callable[["CandidateConfiguration"], Mapping[str, Any] | None]
    always: bool = False


def _entries(path_field: str, rows_field: str, entry: Callable[[Any], Any]) -> Callable[..., Any]:
    def rows(config: "CandidateConfiguration") -> Mapping[str, Any] | None:
        if getattr(config, path_field) is None:
            return None
        return {analysis_id: entry(found) for analysis_id, found in getattr(config, rows_field).items()}
    return rows


def _table(name: str, entry: Callable[[Any], Any], *, always: bool = False) -> RowDecisionTable:
    return RowDecisionTable(f"release_policy.{name}", _entries(f"{name}_path", name, entry), always)


def _value(found: Any) -> dict[str, str]:
    return {"source": found.value, "reason": found.reason}


def _decision(found: EffectScaleDecision) -> dict[str, str]:
    """An effect-scale decision as the contract records it: its optional columns (#647) only when
    given, so every receipt made before they existed still records exactly what its decisions say."""
    entry = asdict(found)
    for name in EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS:
        if not entry[name]:
            del entry[name]
    return entry


def _sample_size_flags(config: "CandidateConfiguration") -> Mapping[str, Any] | None:
    """The screen's n flags, by the bytes it read: only for a screen that carries n verdicts at all."""
    screen = config.effect_scale_screen
    if config.base.effect_scale_screen_path is None or not any(row.n_status for row in screen.values()):
        return None
    return {analysis_id: {"checksum": row.checksum, "n_reason": row.n_reason}
            for analysis_id, row in screen.items() if row.n_status == "flag"}


#: Every reviewed table that decides one Analysis's admission, scale or counts, declared once: a
#: receipt's contract records each, and a saved render is bound to them row by row
#: (``render_decisions``), on every route that checks it. A new table joins by being declared here
#: or in :data:`OUTSIDE_ROW_DECISIONS`; a test refuses one in neither.
ROW_DECISION_TABLES: Mapping[str, RowDecisionTable] = {
    "reviewed_exclusions": _table("reviewed_exclusions", _value, always=True),
    "effect_scale_decisions": _table("effect_scale_decisions", _decision, always=True),
    "hits_decisions": _table("hits_decisions", _value, always=True),
    "direction_checks": _table("direction_checks", asdict, always=True),
    # opengwasdb#579, #371: recorded in this shape before they joined the list.
    "case_count_overrides": _table("case_count_overrides", lambda f: {"n_cases": f.value, "reason": f.reason}),
    "p_value_tests": _table("p_value_tests", lambda f: {"p_value_test": f.value, "reason": f.reason}),
    # #647: a total, a column opt-out, a confirmation, an admission, a placeholder exclusion, a new flag.
    "sample_size_overrides": _table("sample_size_overrides", asdict),
    "sample_size_column_exclusions": _table("sample_size_column_exclusions", lambda reason: {"reason": reason}),
    "sample_size_confirmations": _table("sample_size_confirmations", asdict),
    "ancestry_admissions": _table("ancestry_admissions", asdict),
    "effect_placeholder_exclusions": _table("effect_placeholder_exclusions", lambda reason: {"reason": reason}),
    "sample_size_flags": RowDecisionTable(
        "the effect-scale screen's n flags (release_policy.effect_scale_screen)", _sample_size_flags),
}
#: The release's reviewed tables that are not row decisions, each with why.
OUTSIDE_ROW_DECISIONS: Mapping[str, str] = {
    "maf_threshold_overrides": "recorded in the contract with the MAF floor it changes; a change re-derives "
                               "the row's floor and so its record, which the receipt then no longer matches",
    "maf_filter_exempt_analyses": "recorded in the contract with the MAF floor it exempts from, as above",
    "effect_scale_screen": "its scale verdict gates resolution only; its n flags are the declared "
                           "sample_size_flags",
}
#: The tables every receipt since #643 records (``DECISIONS_RECORDED_KEY`` lists them).
DECISION_TABLES: tuple[str, ...] = tuple(name for name, table in ROW_DECISION_TABLES.items() if table.always)
#: The contract key that lists the tables of ``DECISION_TABLES`` it recorded. A receipt made before
#: these were all recorded lacks it, or lists fewer, so a render on it cannot be checked (#643).
DECISIONS_RECORDED_KEY = "reviewed_decision_tables"


def reviewed_decisions(config: CandidateConfiguration) -> dict[str, dict[str, Any]]:
    """Each row decision table the release names (:data:`ROW_DECISION_TABLES`), ``analysis_id ->
    entry``, as plain JSON data.

    A table the release does not name is absent, so "no table" and "not listed" both read as no
    decision. The receipt's contract records exactly this, and the check that a saved render is
    still current recomputes it from the config as it now stands.
    """
    found: dict[str, dict[str, Any]] = {}
    for name, table in ROW_DECISION_TABLES.items():
        rows = table.rows(config)
        if rows is not None:
            found[name] = json.loads(json.dumps(rows, sort_keys=True))
    return found


def compute_resolution_contract(config: CandidateConfiguration) -> dict[str, Any]:
    """The registry-recomputable slice of what a resolution run depends on.

    Every value here is a registry fact or a content fingerprint of a declared
    Reference Resource -- never a statistic. ``verify_records`` recomputes this
    from the current config and files and requires it to equal the receipt, so a
    changed gate, ancestry reference, fine-group map, extraction panel, or
    reference-AF resource invalidates the records that were resolved against the
    old one.
    """
    ancestry_resource = config.base.reference_resources.get(
        config.base.ancestry_reference_resource_id
    )
    if ancestry_resource is None:
        raise CandidateError(
            f"ancestry_assignment.reference_resource_id "
            f"{config.base.ancestry_reference_resource_id!r} is not a declared Reference Resource"
        )
    fine_group_map = dict(ancestry_resource.auxiliary_paths).get("fine_group_map")
    if not fine_group_map:
        raise CandidateError(
            f"Reference Resource {ancestry_resource.resource_id!r} declares no fine_group_map"
        )

    gates = _mapping(config.ancestry_block.get("gates"))
    extraction_panel = config.ancestry_block.get("extraction_panel")
    extraction_panel_path = str(extraction_panel) if extraction_panel else None

    af_references: list[dict[str, Any]] = []
    for ancestry, resource_id in config.base.effect_scale_reference_resources:
        resource = config.base.reference_resources.get(resource_id)
        if resource is None or not resource.location:
            continue
        af_references.append(
            {
                "ancestry": ancestry,
                "resource_id": resource_id,
                "location": resource.location,
                "sha256": sha256_file(Path(resource.location)),
            }
        )

    opengwasdb_version, opengwasdb_resolver_sha256 = resolver_tool_identity(config)
    contract = {
        "source_reader_capability": config.reader_capability,
        "maf_floor": config.ancestry_block.get("maf_floor", 0.01),
        "gates": {
            "tau": gates.get("tau", 0.50),
            "delta": gates.get("delta", 0.20),
            "n_min": gates.get("n_min", 5000),
            "residual_max": gates.get("residual_max", 0.06),
        },
        "extraction_panel": extraction_panel_path,
        "extraction_panel_sha256": (
            sha256_file(Path(extraction_panel_path)) if extraction_panel_path else None
        ),
        "ancestry_reference": ancestry_resource.location,
        "ancestry_reference_sha256": sha256_file(Path(ancestry_resource.location)),
        "ancestry_groups": fine_group_map,
        "ancestry_groups_sha256": sha256_file(Path(fine_group_map)),
        "af_references": af_references,
        "opengwasdb_version": opengwasdb_version,
        "opengwasdb_resolver_sha256": opengwasdb_resolver_sha256,
    }
    # A declared resolver (#557) is named in the contract, and its install is
    # read again at verify: a release with none adds no keys.
    if config.base.resolver is not None:
        if config.base.resolver.executable is not None:
            contract["opengwasdb_executable"] = config.base.resolver.executable
            contract["opengwasdb_commit"] = config.base.resolver.commit
        # The Variant Reference the declared resolver measured against, by path
        # and content: a changed or missing file makes the records stale (#557).
        axis = resolver_variant_reference(config)
        contract["resolver_variant_reference"] = axis
        if axis is not None and not Path(axis).is_file():
            raise CandidateError(f"the resolver's Variant Reference {axis} is not a file")
        contract["resolver_variant_reference_sha256"] = sha256_file(Path(axis)) if axis else None
    # A Column Map and a liftover chain are part of the contract by checksum, so
    # a record resolved under another one is stale (#292). A release with
    # neither adds no keys, so every existing receipt's contract is unchanged.
    column_map = column_map_binding(config)
    if column_map is not None:
        contract["column_map"] = column_map.fingerprint()
    chain = liftover_chain(config)
    if chain is not None:
        # The declared checksum: the resolve stage refused the run unless the
        # file's own bytes were these (#292).
        contract["liftover_chain"] = {
            "resource_id": config.base.liftover_chain_resource_id,
            "location": chain[0],
            "sha256": chain[1],
        }
    # Keep the legacy no-mapping contract byte-for-byte compatible. A newly
    # configured mapping changes both the manifest and this receipt contract.
    if config.imputation_score_declarations is not None:
        contract["imputation_score_declarations"] = str(config.imputation_score_declarations)
        contract["imputation_score_declarations_sha256"] = sha256_file(
            config.imputation_score_declarations
        )
    # A configured MAF floor is part of the resolution contract: changing the
    # default or the exemption rule re-derives every manifest row's
    # maf_threshold, so a receipt resolved under the old rule must be rejected
    # rather than silently frozen. A no-MAF (omitted) config adds no keys, so the
    # legacy contract stays byte-for-byte compatible.
    if config.maf_threshold is not None:
        contract["maf_threshold"] = config.maf_threshold
        contract["maf_filter_exempt_genotyping_technologies"] = list(
            config.maf_filter_exempt_genotyping_technologies
        )
        # The reviewed per-Analysis exemptions and their recorded reasons are
        # named here too, so the rationale for a ``NaN`` floor is auditable in
        # the run's own receipt and not only in the committed table.
        if config.maf_filter_exempt_analyses_path is not None:
            contract["maf_filter_exempt_analyses"] = str(
                config.maf_filter_exempt_analyses_path
            )
            contract["maf_filter_exempt_analyses_reasons"] = dict(
                config.maf_filter_exempt_analyses
            )
        # opengwasdb#371: each override, with its recorded reason.
        if config.maf_threshold_overrides_path is not None:
            contract["maf_threshold_overrides"] = {
                analysis_id: {"maf_threshold": found.value, "reason": found.reason}
                for analysis_id, found in config.maf_threshold_overrides.items()
            }
    # ADR 0046 §9 (#643, #647): each row decision (ROW_DECISION_TABLES): reviewed scales, repairs,
    # counts, totals, case counts (opengwasdb#579), p-value tests (opengwasdb#371), and the rest. Recorded, never in the settings digest: a decision changes
    # only its own Analysis's resolver row, and so only its own record's fingerprint.
    contract.update(reviewed_decisions(config))
    contract[DECISIONS_RECORDED_KEY] = list(DECISION_TABLES)
    # The effective Quality Check thresholds, defaults included, and the
    # release's overrides (#285): changing a shared default or an override makes
    # the receipt stale. A receipt written before #285 lacks the key and is
    # stale too. Re-running the resolve stage rewrites it, reusing every record:
    # thresholds are not in the resolver's fingerprint (#284).
    contract["quality_checks"] = quality_checks.receipt_contract(config.quality_check_overrides)
    # A shared Hybrid's receipt splits its settings (ADR 0046 §2): the shared policy, which
    # every Source Collection's must equal, by digest; this collection's own tables, recorded;
    # and its redistribution terms (§6). Any other release adds no keys.
    if config.base.shared_hybrid:
        contract["shared_policy_digest"] = shared_policy_digest(config)
        contract["collection_policy"] = collection_policy(config)
        contract["redistribution"] = (
            config.base.redistribution.as_dict() if config.base.redistribution is not None else None
        )
    return contract


def recorded_config_path(path: Path, repo_root: Path | None) -> str:
    """``path``, resolved, relative to ``repo_root`` when it lies inside it, so another checkout reads its own."""
    resolved = Path(path).resolve()
    if repo_root is not None:
        try:
            return resolved.relative_to(Path(repo_root).resolve()).as_posix()
        except ValueError:
            pass
    return str(resolved)


def build_resolution_receipt(
    *,
    manifest_rows: Sequence[ResolverRow],
    config: CandidateConfiguration,
    manifest_path: Path,
    area: ResolutionArea,
    kept: Mapping[str, KeptRecord],
    argv: Sequence[str],
    checkpoint_digest: str,
    index: Mapping[str, Any],
    override: Mapping[str, Any] | None = None,
    invocation: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Bind a successful resolver run to its contract and the records it kept.

    ``invocation`` is the Manifest Generation command that ran the resolve
    stage, so a later emit can record the commands that reproduce its bundle.

    ``override`` is the executable that ran in place of the pinned
    ``opengwasdb`` (its ``path`` and ``sha256``), or ``None``: the
    verification-only ``--resolver`` flag (#287), recorded so a receipt made by
    another resolver is never mistaken for the pinned one's.

    ``records`` names, in manifest order, each Analysis's kept Resolution Record
    in the Source Collection's resolution area: its fingerprint digest, its
    checksum and its path in the area (#284). It names exactly this Selection's
    records, whether this run resolved them or reused them. ``checkpoint_digest``
    names the checkpoint the run resolved into; ``settings_digest`` is the settings alone
    (formula 2), and the build is the contract's (ADR 0045 §1 as amended, 27 Dec 2026).
    """
    contract = compute_resolution_contract(config)
    index_version = index.get("opengwasdb_version")
    index_git_hash = index.get("opengwasdb_git_hash")
    if not isinstance(index_version, str) or not isinstance(index_git_hash, str):
        raise CandidateError(
            "resolver index does not report its opengwasdb_version and "
            "opengwasdb_git_hash; refusing to write a resolution receipt"
        )
    if index_version != contract["opengwasdb_version"]:
        raise CandidateError(
            "resolver index reports opengwasdb version "
            f"{index_version!r} but the installed opengwasdb is "
            f"{contract['opengwasdb_version']!r}; refusing to write a resolution receipt"
        )
    declared_commit = contract.get("opengwasdb_commit")
    if declared_commit is not None and index_git_hash != declared_commit:
        raise CandidateError(
            f"resolver index reports opengwasdb commit {index_git_hash!r} but the release "
            f"declares {declared_commit}; refusing to write a resolution receipt"
        )
    records: dict[str, dict[str, str]] = {}
    for row in manifest_rows:
        record = kept.get(row.analysis_id)
        if record is None:
            raise CandidateError(f"{row.analysis_id}: no Resolution Record was kept for the receipt")
        records[row.analysis_id] = record.as_receipt_entry()
    return {
        "receipt_schema_version": RECEIPT_SCHEMA_VERSION,
        "record_schema_version": SUPPORTED_RECORD_SCHEMA_VERSION,
        "manifest_sha256": sha256_file(manifest_path),
        "analysis_ids": [row.analysis_id for row in manifest_rows],
        "resolver": {
            "argv": list(argv),
            "settings_digest": release_settings_digest(config),
            "settings_formula": SETTINGS_FORMULA,
            "checkpoint_digest": checkpoint_digest,
            "opengwasdb_version": index_version,
            "opengwasdb_git_hash": index_git_hash,
            "override": dict(override) if override is not None else None,
            **({"invocation": invocation} if invocation else {}),
            # The release config this receipt was made under, as it was resolved (#643 F2 review): a
            # later check reloads it to compare reviewed decisions, never re-splitting the command.
            "config": recorded_config_path(config.base.path, repo_root),
        },
        "contract": contract,
        "resolution_area": str(area.root),
        "records": records,
    }


def write_resolution_receipt(path: Path, receipt: Mapping[str, Any]) -> None:
    """Write the receipt atomically and durably, replacing an earlier run's."""
    atomic_write_bytes(
        path,
        (json.dumps(receipt, indent=2, sort_keys=False) + "\n").encode("utf-8"),
        path.parent,
        overwrite=True,
    )


def read_resolution_receipt(path: Path) -> dict[str, Any]:
    """Read and version-check a resolution receipt, or raise :class:`CandidateError`."""
    if not path.is_file():
        raise CandidateError(
            f"resolution receipt is missing: {path}; the records must be produced by the "
            "workflow's resolve stage, not hand-assembled"
        )
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CandidateError(f"resolution receipt {path} is not valid JSON: {exc}") from exc
    if not isinstance(receipt, Mapping):
        raise CandidateError(f"resolution receipt {path} is not a JSON mapping")
    receipt_schema_version = receipt.get("receipt_schema_version")
    if receipt_schema_version in HISTORICAL_RECEIPT_SCHEMA_VERSIONS:
        raise CandidateError(
            f"resolution receipt {path} has receipt_schema_version "
            f"{receipt_schema_version!r}: a historical receipt, whose records lived in "
            "the Store Release's own Work Root before Resolution Records were kept per "
            "Source Collection (#284). It stays the provenance of the candidate it "
            "produced but cannot be verified again; re-run the resolve stage"
        )
    if receipt_schema_version != RECEIPT_SCHEMA_VERSION:
        raise CandidateError(
            f"resolution receipt {path} has incompatible receipt_schema_version "
            f"{receipt_schema_version!r}; this registry writes and reads "
            f"{RECEIPT_SCHEMA_VERSION}"
        )
    record_schema_version = receipt.get("record_schema_version")
    if record_schema_version != SUPPORTED_RECORD_SCHEMA_VERSION:
        raise CandidateError(
            f"resolution receipt {path} has incompatible record_schema_version "
            f"{record_schema_version!r}; this registry finalises "
            f"{SUPPORTED_RECORD_SCHEMA_VERSION}"
        )
    missing = sorted(RECEIPT_KEYS - set(receipt))
    if missing:
        raise CandidateError(f"resolution receipt {path} is missing key(s) {missing}")
    unknown = sorted(set(receipt) - RECEIPT_KEYS)
    if unknown:
        raise CandidateError(
            f"resolution receipt {path} has unknown key(s) {unknown}; this registry "
            f"reads only {sorted(RECEIPT_KEYS)}"
        )
    return dict(receipt)


def _verify_receipt(
    *,
    manifest_rows: Sequence[ResolverRow],
    records: Sequence[Mapping[str, Any]],
    kept: Mapping[str, KeptRecord],
    receipt: Mapping[str, Any],
    config: CandidateConfiguration,
    manifest_path: Path,
    receipt_path: Path,
) -> list[str]:
    """Require the current contract and every record digest to match the receipt.

    This is the deep, registry-side staleness check. It never recomputes the
    resolver's fingerprint math; it recomputes the *inputs* that determine it,
    compares them to the receipt the successful run wrote, and requires each
    record to still carry the exact digest that run bound.
    """
    failures: list[str] = []
    try:
        current_contract = compute_resolution_contract(config)
    except (CandidateError, OSError) as exc:
        return [
            "current resolution contract cannot be recomputed, so the resolver "
            f"records cannot be proven current: {exc}"
        ]

    receipt_contract = receipt.get("contract")
    if not isinstance(receipt_contract, Mapping):
        failures.append(f"resolution receipt {receipt_path} has no contract mapping")
    else:
        failures.extend(_contract_differences(receipt_contract, current_contract))

    current_manifest_sha = sha256_file(manifest_path)
    if receipt.get("manifest_sha256") != current_manifest_sha:
        failures.append(
            "the resolver manifest changed since the successful resolve; resolution "
            f"must be re-run (receipt {receipt.get('manifest_sha256')!r}, current "
            f"{current_manifest_sha!r})"
        )

    expected_ids = [row.analysis_id for row in manifest_rows]
    receipt_ids = receipt.get("analysis_ids")
    if receipt_ids != expected_ids:
        failures.append(
            "the resolution receipt accounts a different Analysis set than the current "
            f"manifest ({receipt_ids!r} != {expected_ids!r})"
        )

    by_id = {record.get("analysis_id"): record for record in records}
    for row in manifest_rows:
        record = by_id.get(row.analysis_id)
        record_ref = kept.get(row.analysis_id)
        if record is None or record_ref is None:
            continue  # parse_receipt_records or account_kept_records reported this.
        fingerprints = record.get("fingerprints")
        digest = (
            fingerprints.get("fingerprint_digest") if isinstance(fingerprints, Mapping) else None
        )
        expected_digest = record_ref.fingerprint_digest
        if digest != expected_digest:
            failures.append(
                f"{row.analysis_id}: resolver fingerprint digest is {digest!r} but the "
                f"successful resolution bound {expected_digest!r}; the record is stale or "
                "was produced by a different run"
            )
    return failures


def _contract_differences(
    receipt_contract: Mapping[str, Any], current_contract: Mapping[str, Any]
) -> list[str]:
    """Name every field of the resolution contract that changed since the receipt."""
    failures: list[str] = []
    for key in sorted(set(receipt_contract) | set(current_contract)):
        before = receipt_contract.get(key)
        after = current_contract.get(key)
        if before != after:
            failures.append(
                f"resolution contract changed since the successful resolve: {key} "
                f"was {before!r}, now {after!r}; resolution must be re-run"
            )
    return failures


# ---------------------------------------------------------------------------
# Release membership and exclusion policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnalysisOutcome:
    """One selected ready Analysis after the release policy was applied."""

    row: SourceInventoryRow
    metadata: AnalysisMetadata
    record: Mapping[str, Any] | None
    included: bool
    exclusion_reason: str
    exclusion_detail: str
    assigned_ancestry: str
    ancestry_assignment_method: str
    original_sd: str
    original_sd_method: str
    stored_effect_scale: str
    sample_size: str
    n_cases: str
    n_controls: str
    #: The emitted INFO columns (stores #175). Default is the no-evidence pair:
    #: literal ``NaN`` and empty triple cells. (:func:`info_score_emission`).
    info_score_threshold: str = "NaN"
    info_score_column: str = ""
    info_score_kind: str = ""
    info_score_provenance: str = ""
    #: The emitted MAF floor (stores #176): the numeric value on resolver
    #: evidence, else literal ``NaN``. (:func:`maf_threshold_emission`).
    maf_threshold: str = "NaN"
    #: Every registered Quality Check's result for this Analysis (#285), in
    #: registry order, whether or not one of them decided its membership.
    check_results: tuple[quality_checks.Finding, ...] = ()
    #: Whose allele frequencies the source holds (opengwasdb ADR 0123): read once, when the
    #: resolver manifest is derived, and rendered from here (:func:`analysis_eaf_source`).
    eaf_source: str = ""

    @property
    def analysis_id(self) -> str:
        return self.row.analysis_id

    @property
    def store_analysis_id(self) -> str:
        """The Store's Analysis id: the connector's when it declares one (#288).

        Resolution, the resolver manifest and the Resolution Records stay keyed
        by the source's id (``analysis_id``); this is the id the bundle's
        ``analyses.tsv`` and its sidecars report.
        """
        return self.metadata.store_analysis_id or self.row.analysis_id

    @property
    def maf_filtered(self) -> bool:
        """True when a MAF floor was emitted on resolver evidence (#203)."""
        return self.maf_threshold != "NaN"


#: Imprecise Source Ancestry Labels that say nothing about the sample (it was not reported, or
#: fell in no named category): no disagreement with any fit. Every other imprecise label is
#: mixed or spans several super-populations (ADR 0046 §5).
UNREPORTED_SOURCE_LABELS: frozenset[str] = frozenset({"NR/Unknown", "Other"})


@dataclass(frozen=True)
class SourceLabelRule:
    """ADR 0046 §5 for a single-ancestry Hybrid: which source labels a fit alone does not overrule."""

    target: str
    imprecise: frozenset[str]

    def disagreement(self, resolved: "AnalysisMetadata") -> str:
        """How `resolved`'s source label disagrees with the Selection's ancestry, or blank."""
        label = resolved.source_ancestry_label
        named = resolved.source_superpopulation
        if named and named != self.target:
            return f"{label!r} names {named}"
        if not named and label in self.imprecise and label not in UNREPORTED_SOURCE_LABELS:
            return f"{label!r} is mixed"
        return ""


def source_label_rule(config: CandidateConfiguration) -> SourceLabelRule | None:
    """The §5 rule of a single-ancestry Hybrid, or ``None`` for any other Store (ADR 0046 §5)."""
    if config.base.build.layout != "hybrid" or config.target_ancestry == quality_checks.MULTI_ANCESTRY_SELECTION:
        return None
    from manifest_generation.source_ancestry import load_imprecise_source_labels

    return SourceLabelRule(config.target_ancestry, frozenset(load_imprecise_source_labels(REPO_ROOT)))


def apply_release_policy(
    rows: Sequence[SourceInventoryRow],
    config: CandidateConfiguration,
    metadata: Mapping[str, AnalysisMetadata],
    records: Mapping[str, Mapping[str, Any]],
    manifest_rows: Sequence[ResolverRow] = (),
    admitted_on: Mapping[str, str] | None = None,
    published: Collection[str] = (),
) -> list[AnalysisOutcome]:
    """Decide membership for every selected ready Analysis, with a reason.

    The order matters and encodes the #152 decision: an Analysis that cannot be
    given a trustworthy Assigned Ancestry, or whose effects cannot be put on the
    release's declared scale, becomes an ``exclude_from_build`` audit row with
    one controlled reason -- never a silently dropped row and never a fabricated
    value. Duplicate-content accessions are not collapsed: each keeps its own
    row and its own decision.

    Every registered Quality Check (``quality_checks``, #285) is evaluated for
    every Analysis and its result kept on the outcome. A failed exclusion check
    excludes at its declared stage; a warning check never changes membership.

    The Store-composition gate (#203) is the *last* one, on purpose: when
    ``store_composition.require_maf_filtered`` is on, an otherwise-included
    Analysis whose emitted ``maf_threshold`` is literal ``NaN`` is excluded as
    ``not_maf_filtered``, but an Analysis that already failed any earlier gate
    keeps that reason. ``not_maf_filtered`` therefore means "admissible except
    for Store composition".

    ``manifest_rows`` are the resolver manifest rows this run resolved, if the
    caller has them: they carry the approved per-Analysis INFO declarations that
    decide the emitted threshold (stores #175). Omitting them emits ``NaN`` for
    every Analysis, the no-declaration behaviour, so the Store-composition gate
    refuses to run without them rather than exclude every Analysis.

    ``admitted_on`` maps each Analysis the published Store admits to the
    ``fingerprint_digest`` of the Resolution Record it was admitted on
    (:func:`manifest_generation.generate_candidate.admitted_fingerprints`). Only
    that record may stand without the Top Hits counts (#643).

    ``published`` names the Analyses the published Store admits: a published row is not judged
    again by a rule newer than it, the source-label rule of ADR 0046 §5 (#647).
    """
    if config.require_maf_filtered and not manifest_rows:
        raise CandidateError(
            "store_composition.require_maf_filtered needs the resolver manifest rows: "
            "without them no Analysis can show an applied MAF floor, and every one "
            "would be excluded as not_maf_filtered"
        )
    # derive_resolver_manifest has refused unknown ids on the whole inventory; an
    # Increment's roster is narrower than the tables, which also name its parent's Analyses.
    config = source_keyed_policy(rows, config, metadata, refuse_unknown=False)
    declaration_by_id = {row.analysis_id: row for row in manifest_rows}
    published = set(published) | set(admitted_on or {})
    label_rule = source_label_rule(config)
    outcomes: list[AnalysisOutcome] = []
    for row in rows:
        if not row.ready:
            continue
        try:
            outcome = _decide(
                row=row,
                resolved=metadata[row.analysis_id],
                tier=config.base.method_tiers[row.study_design],
                record=records.get(row.analysis_id),
                config=config,
                declaration=declaration_by_id.get(row.analysis_id),
                admitted_on=(admitted_on or {}).get(row.analysis_id),
                label_rule=None if row.analysis_id in published else label_rule,
            )
        except quality_checks.QualityCheckError as exc:
            raise CandidateError(str(exc)) from exc
        if config.require_maf_filtered and outcome.included and not outcome.maf_filtered:
            outcome = replace(
                outcome,
                included=False,
                exclusion_reason="not_maf_filtered",
                exclusion_detail=_not_maf_filtered_detail(
                    declaration_by_id.get(row.analysis_id),
                    records.get(row.analysis_id),
                    metadata[row.analysis_id],
                ),
            )
        outcomes.append(outcome)
    return outcomes


def _not_maf_filtered_detail(
    declaration: ResolverRow | None,
    record: Mapping[str, Any] | None,
    metadata: AnalysisMetadata,
) -> str:
    """The ``not_maf_filtered`` audit detail (issue #203).

    Names the requested floor, the resolver's own MAF state, the Analysis's
    genotyping technologies, and the off-reference share of its build-eligible
    rows, so the exclusion can be judged from the Source Metadata Table alone. Absence is
    rendered explicitly (``undeclared``, ``unrecorded``, ``?``), never as a zero
    count or as a declared ``NaN``.
    """
    diagnostics = record_section(record, "diagnostics")
    declared = declaration.maf_threshold if declaration is not None else "undeclared"
    state = str(diagnostics.get("maf_state") or "unrecorded")
    technologies = "; ".join(metadata.genotyping_technologies) or "unrecorded"
    off = diagnostic_count(diagnostics.get("build_eligible_rows_off_variant_reference"))
    eligible = diagnostic_count(diagnostics.get("build_eligible_rows"))
    return (
        f"no MAF floor applied (requested maf_threshold={declared}, "
        f"resolver maf_state={state}, genotyping_technology={technologies}); "
        f"{off} of {eligible} build-eligible rows are off the variant reference (#203)"
    )


def _decide(
    *,
    row: SourceInventoryRow,
    resolved: AnalysisMetadata,
    tier: Any,
    record: Mapping[str, Any] | None,
    config: CandidateConfiguration,
    declaration: ResolverRow | None = None,
    admitted_on: str | None = None,
    label_rule: "SourceLabelRule | None" = None,
) -> AnalysisOutcome:
    """One Analysis's membership: release policy, with Quality Checks in its slots.

    The order is the #152 decision. Each ``Stage`` is a slot where the first
    failed exclusion check at that stage decides; a new stage needs a slot here.
    """
    tier = decided_tier(row.analysis_id, tier, config)
    stored_effect_scale = tier.stored_effect_scale
    eaf_source = declaration.eaf_source if declaration is not None else analysis_eaf_source(row, resolved)
    panel = eaf_source == REFERENCE_PANEL_EAF_SOURCE
    # Case-control semantics are the method tier's ``sample_size_kind``, not its
    # effect scale. ukb-b's binary traits are on the SD scale -- BOLT-LMM
    # standardises every trait, so the provider reports ``units: SD`` for all
    # 2,514 Analyses -- while their sample size is a case/control split, and
    # OGS-00009 carries both (#289). Reading the scale instead dropped the
    # counts of its 1,846 case-control Analyses.
    case_control = tier.sample_size_kind == "case_control"
    # The phenotype-SD handling is the scale's: a non-quantitative scale has no SD
    # to estimate, and is emitted as ``binary_trait``.
    non_quantitative_scale = stored_effect_scale in NON_QUANTITATIVE_EFFECT_SCALES
    sample_size, cases, controls = _case_counts_of(row.analysis_id, resolved, tier, config)
    n_cases = cases if case_control else ""
    n_controls = controls if case_control else ""
    emitted_info = info_score_emission(declaration, record)
    emitted_maf = maf_threshold_emission(declaration, record)
    # Every check measures every Analysis, so the sidecar records each result
    # whatever decides membership below.
    findings = quality_checks.evaluate(
        quality_checks.Subject(
            analysis_id=row.analysis_id,
            record=record,
            stored_effect_scale=stored_effect_scale,
            selection_ancestry=config.target_ancestry,
            effect_placeholder_reason=config.effect_placeholder_exclusions.get(row.analysis_id),
            source_superpopulation=resolved.source_superpopulation,
            trust_source_ancestry_without_af=config.trust_source_ancestry_without_af,
            keep_unassigned_ancestry_as_warning=config.keep_unassigned_ancestry_as_warning,
            panel_frequency=panel,
            direction_check=config.direction_checks.get(row.analysis_id),
            source_sha256=declaration.checksum if declaration is not None else row.sha256,
        ),
        config.quality_check_overrides,
    )

    def make(
        *,
        included: bool,
        reason: str = "",
        detail: str = "",
        assigned: str = "",
        method: str = "unassigned",
        original_sd: str = "",
        sd_method: str | None = None,
    ) -> AnalysisOutcome:
        return AnalysisOutcome(
            row=row,
            metadata=resolved,
            record=record,
            included=included,
            exclusion_reason=reason,
            exclusion_detail=detail,
            assigned_ancestry=assigned,
            ancestry_assignment_method=method,
            original_sd=original_sd,
            original_sd_method=sd_method or _panel_sd_method(tier.original_sd_method, eaf_source),
            stored_effect_scale=stored_effect_scale,
            sample_size=sample_size,
            n_cases=n_cases,
            n_controls=n_controls,
            info_score_threshold=emitted_info[0],
            info_score_column=emitted_info[1],
            info_score_kind=emitted_info[2],
            info_score_provenance=emitted_info[3],
            maf_threshold=emitted_maf,
            check_results=findings,
            eaf_source=eaf_source,
        )

    def excluded_by(finding: quality_checks.Finding, **carried: str) -> AnalysisOutcome:
        return make(included=False, reason=finding.reason, detail=finding.detail, **carried)

    # The owner's removals come first: nothing a record says can keep them (#643).
    removed = config.reviewed_exclusions.get(row.analysis_id)
    if removed is not None:
        return make(included=False, reason="reviewed_exclusion", detail=f"{removed.reason} ({removed.value})")

    if not sample_size or _non_positive(sample_size):
        return make(
            included=False,
            reason="missing_sample_size",
            detail="resolved sample_size is empty or non-positive",
        )

    if record is None:
        return make(included=False, reason="resolution_failed", detail="no resolver record")
    if record.get("status") != "success":
        error = str(record.get("error") or "resolver returned controlled_failure")
        if _effect_consistency_refused(record):
            return make(included=False, reason="effect_consistency_refused", detail=error)
        return make(included=False, reason="resolution_failed", detail=error)

    # Slot RESOLVED: checks on the record before its Assigned Ancestry is read
    # (build-eligible rows, the reviewed effect-placeholder listing).
    failed = quality_checks.first_exclusion(findings, Stage.RESOLVED)
    if failed is not None:
        return excluded_by(failed)

    # Top Hits by beta/SE and by P that disagree (opengwasdb ADR 0124) are a review prompt:
    # the Analysis is held until a person has read its paper and listed it in
    # release_policy.hits_decisions (#643).
    # A record resolved afresh without the counts was not measured, and that is never a pass.
    unmeasured = _hits_not_measured(record, admitted_on)
    if unmeasured:
        return make(included=False, reason="hits_not_measured", detail=unmeasured)
    held = _unreviewed_hits_disagreement(record, row.analysis_id, config)
    if held:
        return make(included=False, reason="hits_disagree_unreviewed", detail=held)

    # A declared score with no usable evidence is *included*: every row is
    # retained and this Analysis emits literal ``NaN`` INFO cells (#176). The
    # record reports ``info_score_state = "no_usable_scores"``, which
    # :func:`info_score_emission` reads as no evidence; it is never a controlled
    # failure and never a refusal here.

    assigned = str(record_section(record, "ancestry").get("assigned_ancestry") or "").strip()
    # A multi-ancestry Selection never emits an Assigned Ancestry (#290), on an
    # excluded row as much as an included one: the fit it measured stays in the
    # sidecar, and the audit row carries no assignment.
    multi_ancestry = config.target_ancestry == quality_checks.MULTI_ANCESTRY_SELECTION
    carried = "" if multi_ancestry else assigned

    # Slot ANCESTRY_READ: EAF orientation. The audit row keeps the value read.
    failed = quality_checks.first_exclusion(findings, Stage.ANCESTRY_READ)
    if failed is not None:
        return excluded_by(failed, assigned=carried)

    # Slot SELECTION: the Assigned Ancestry check (ADR 0036). An assignment that
    # is a super-population code is carried as af_assigned, even when it is
    # not the Selection's.
    failed = quality_checks.first_exclusion(findings, Stage.SELECTION)
    if failed is not None:
        if assigned in SUPERPOPULATIONS and not multi_ancestry:
            return excluded_by(
                failed, assigned=assigned, method=SOURCE_TRUSTED_NO_AF if panel else "af_assigned"
            )
        return excluded_by(failed)
    # ADR 0046 §5: a fit to the Selection's ancestry does not admit an Analysis whose source label
    # is mixed or names another ancestry; a reviewer's row for the file read does.
    disagreeing = label_rule.disagreement(resolved) if label_rule is not None else ""
    if disagreeing:
        admission = config.ancestry_admissions.get(row.analysis_id)
        if admission is None or admission.source_sha256 != row.sha256:
            why = ("no release_policy.ancestry_admissions row names it" if admission is None else
                   f"its release_policy.ancestry_admissions row is for {admission.source_sha256}, not the file read, "
                   f"{row.sha256}")
            return make(
                included=False, reason="ancestry_label_unreviewed",
                detail=f"its source label {disagreeing}, so its fit to {config.target_ancestry} alone does not admit "
                       f"it, and {why} (ADR 0046 §5)",
                assigned=assigned, method=SOURCE_TRUSTED_NO_AF if panel else "af_assigned",
            )
    # A warning-level Assigned Ancestry result is a declared policy that keeps
    # the Analysis: #287's source-trusted assignment takes the Source Metadata
    # Table's super-population, while #290's keeps it unassigned. A
    # multi-ancestry Selection (#290) records the fit and never assigns it.
    method = "af_assigned"
    if multi_ancestry:
        assigned, method = "", "unassigned"
    else:
        warning = next(
            (
                finding
                for finding in findings
                if finding.name == "assigned_ancestry"
                and finding.result is quality_checks.Result.WARNING
            ),
            None,
        )
        if warning is not None:
            if quality_checks.kept_unassigned(warning):
                assigned, method = "", "unassigned"
            else:
                assigned, method = resolved.source_superpopulation, SOURCE_TRUSTED_NO_AF
    # The LD panel's frequencies were fitted to nothing: the Assigned Ancestry the resolver
    # records is the publication's (opengwasdb ADR 0123, ADR 0046 §8).
    if panel and assigned:
        method = SOURCE_TRUSTED_NO_AF

    # From here the Analysis has the Selection's ancestry; the only remaining
    # question is whether its effects are on the release's scale.
    if case_control and (not _positive(n_cases) or not _positive(n_controls)):
        return make(
            included=False,
            reason="missing_case_control_counts",
            detail=f"n_cases={n_cases or 'empty'} n_controls={n_controls or 'empty'}",
            assigned=assigned,
            method=method,
        )

    # Slot TARGET_ANCESTRY: the phenotype SD.
    failed = quality_checks.first_exclusion(findings, Stage.TARGET_ANCESTRY)
    if failed is not None:
        return excluded_by(failed, assigned=assigned, method=method)

    # Nothing excluded it, so every exclusion check must have tested it.
    quality_checks.require_measured(findings, row.analysis_id)
    if non_quantitative_scale:
        return make(
            included=True,
            assigned=assigned,
            method=method,
            original_sd="",
            sd_method="binary_trait",
        )
    # A scale the method tier declares has no SD to estimate (#300): included
    # on the tier's method with original_sd blank, as OGS-00007 carries it.
    if any(
        finding.name == "phenotype_sd" and finding.result is quality_checks.Result.NOT_APPLICABLE
        for finding in findings
    ):
        return make(included=True, assigned=assigned, method=method, original_sd="")
    # The phenotype_sd check passed, so this is a positive finite estimate.
    estimate = record_section(record_section(record, "phenotype_sd"), "estimate")
    return make(
        included=True,
        assigned=assigned,
        method=method,
        original_sd=format_sidecar_float(float(estimate["sd"])),
        sd_method=str(estimate.get("method") or tier.original_sd_method),
    )


#: Their names in a record's ``diagnostics.effect_consistency`` (opengwasdb ADR 0124; an engine
#: before 0.45.0 records none of them).
HITS_FIELDS: tuple[str, ...] = (
    "n_hits_z", "n_hits_p", "n_z_only_far", "n_p_only_far", "n_rows_scanned", "hits_disagree",
)


def _hits_not_measured(record: Mapping[str, Any], admitted_on: str | None) -> str:
    """The hold detail of a record without the Top Hits counts that may not stand so, else blank (#643).

    Not measured is never a pass. The one exception is the record the published Analysis was
    admitted on, matched by its ``fingerprint_digest`` (`admitted_on`, from the published
    Resolution Receipts): nothing about that Analysis has changed, and the engine that resolved
    it (0.14.1 for OGS-00011) recorded no counts. Any other record without them is held, an
    older build's included: an Analysis new to the Store, or one resolved afresh. (A source
    with no P at all, a GWAS-VCF or BESD file, records zero counts: nothing could disagree, so
    it is not held.)
    """
    measured = record_section(record_section(record, "diagnostics"), "effect_consistency")
    absent = [name for name in HITS_FIELDS if measured.get(name) is None]
    if not absent:
        return ""
    fingerprints = record_section(record, "fingerprints")
    digest = fingerprints.get("fingerprint_digest")
    if admitted_on is not None and digest == admitted_on:
        return ""
    build = str(fingerprints.get("opengwasdb_version") or "(no recorded build)")
    why = ("it is not the record its published Analysis was admitted on" if admitted_on is not None
           else "it is new to the Store")
    return (
        f"Top Hits by beta/SE and by P were not measured: resolved by opengwasdb {build}, its record "
        f"lacks {', '.join(absent)}, and {why}; not measured is never a pass (opengwasdb ADR 0124, #643)"
    )


def _unreviewed_hits_disagreement(
    record: Mapping[str, Any], analysis_id: str, config: CandidateConfiguration
) -> str:
    """The hold detail of a record whose ``hits_disagree`` no reviewed decision settles, else blank."""
    measured = record_section(record_section(record, "diagnostics"), "effect_consistency")
    if measured.get("hits_disagree") is not True or analysis_id in config.hits_decisions:
        return ""
    counts = ", ".join(
        f"{key}={measured.get(key)}"
        for key in ("n_hits_z", "n_hits_p", "n_z_only_far", "n_p_only_far", "n_rows_scanned")
    )
    return (
        f"Top Hits by beta/SE and by P disagree ({counts}); no release_policy.hits_decisions row "
        "settles it (opengwasdb ADR 0124)"
    )


def _non_positive(value: str) -> bool:
    try:
        return float(value) <= 0
    except ValueError:
        return True


def _positive(value: str) -> bool:
    """True only for a parseable, strictly positive count; zero is absence here."""
    try:
        return float(value) > 0
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Bundle table and sidecar rendering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateTables:
    """The deterministic, byte-stable bundle files for one candidate."""

    analyses_tsv: str
    source_readiness_tsv: str
    ancestry_tsv: str
    sd_estimation_tsv: str
    exclusions_tsv: str
    reference_overlap_tsv: str
    reference_overlap: Mapping[str, Any]
    reference_overlap_errors: tuple[str, ...]
    store_composition: Mapping[str, Any]
    inventory_rows: int
    included_rows: int
    excluded_rows: int
    exclusion_counts: Mapping[str, int]
    ancestry_check: str
    sd_check: str
    effect_scale_check: str
    warnings: tuple[str, ...]
    #: ``sidecars/quality_checks.tsv``: one row per selected Analysis (#285).
    quality_checks_tsv: str = ""
    #: ``sidecars/analysis_targets.tsv`` (#300), or empty when no Analysis has a target.
    analysis_targets_tsv: str = ""
    #: Acquisition's evidence (:func:`acquisition_evidence`): sidecar name -> text.
    acquisition_evidence: Mapping[str, str] = field(default_factory=dict)
    #: Each applied Quality Check's summary, keyed by name (#285).
    quality_checks: Mapping[str, CheckSummary] = field(default_factory=dict)


def build_candidate_tables(
    *,
    inventory_rows: Sequence[SourceInventoryRow],
    outcomes: Sequence[AnalysisOutcome],
    config: CandidateConfiguration,
    index_summary: Mapping[str, Any],
    acquisition_evidence: Mapping[str, str] | None = None,
    parent_columns: Sequence[str] | None = None,
) -> CandidateTables:
    """Render every bundle table/sidecar in manifest order, deterministically.

    ``acquisition_evidence`` is carried as it is (:func:`acquisition_evidence`), less the
    regions of the Analyses that are excluded.
    ``parent_columns``, an Increment's parent header, replaces the columns
    this release would choose (:func:`increment_analyses_columns`).

    Nothing here depends on completion order or worker count: rows are indexed
    by the frozen inventory's order and every derived value is a pure function
    of the inventory, the candidate metadata, and the resolver record.
    """
    duplicate_membership: dict[str, str] = {}
    for group in duplicate_content_groups(inventory_rows):
        label = "+".join(group.analysis_ids)
        for analysis_id in group.analysis_ids:
            duplicate_membership[analysis_id] = label

    outcome_by_id = {outcome.analysis_id: outcome for outcome in outcomes}
    emitted_config = source_keyed_policy(
        [outcome.row for outcome in outcomes], config,
        {outcome.analysis_id: outcome.metadata for outcome in outcomes}, refuse_unknown=False,
    )
    analyses_rows = [
        _analyses_row(index, outcome, emitted_config) for index, outcome in enumerate(outcomes)
    ]

    readiness_rows: list[dict[str, str]] = []
    for row in inventory_rows:
        membership = "not_ready"
        if row.ready:
            membership = "included" if outcome_by_id[row.analysis_id].included else "excluded"
        record = row.as_dict()
        record["duplicate_content_group"] = duplicate_membership.get(row.analysis_id, "")
        record["candidate_membership"] = membership
        readiness_rows.append(record)

    ancestry_rows = [
        _ancestry_row(outcome, config) for outcome in outcomes
    ]
    sd_rows = [_sd_row(outcome, config, index_summary) for outcome in outcomes]
    exclusion_rows = [
        _exclusion_row(outcome) for outcome in outcomes if not outcome.included
    ]
    overlap_rows, overlap_summary, overlap_errors = _reference_overlap(outcomes, config)

    exclusion_counts: dict[str, int] = {}
    for outcome in outcomes:
        if not outcome.included:
            exclusion_counts[outcome.exclusion_reason] = (
                exclusion_counts.get(outcome.exclusion_reason, 0) + 1
            )
    unknown = sorted(set(exclusion_counts) - set(controlled_exclusion_categories()))
    if unknown:
        raise CandidateError(f"internal error: uncontrolled exclusion reason(s): {unknown}")

    ancestry_check, sd_check, effect_scale_check, warnings = _derive_checks(
        outcomes, sd_rows, exclusion_counts, duplicate_membership, config
    )
    store_composition = _store_composition(outcomes, config)
    warnings.extend(_store_composition_warnings(store_composition))
    quality_checks_tsv, quality_check_summary = _quality_check_tables(outcomes, config)
    warnings.extend(quality_checks.warning_lines(quality_check_summary))
    targets = [
        # The Store's Analysis id, like every other sidecar: this one joins to
        # ``analyses.tsv`` (#288).
        {"analysis_id": outcome.store_analysis_id}
        | {column: getattr(outcome.metadata, column) for column in ANALYSIS_TARGETS_COLUMNS[1:]}
        for outcome in outcomes
        if outcome.metadata.targeted
    ]

    return CandidateTables(
        analyses_tsv=_render_tsv(
            increment_analyses_columns(parent_columns, outcomes, analyses_rows)
            if parent_columns is not None
            else analyses_columns(outcomes, analyses_rows),
            analyses_rows,
        ),
        source_readiness_tsv=_render_tsv(SOURCE_READINESS_COLUMNS, readiness_rows),
        ancestry_tsv=_render_tsv(ANCESTRY_SIDECAR_COLUMNS, ancestry_rows),
        sd_estimation_tsv=_render_tsv(SD_ESTIMATION_SIDECAR_COLUMNS, sd_rows),
        exclusions_tsv=_render_tsv(EXCLUSION_COLUMNS, exclusion_rows),
        reference_overlap_tsv=_render_tsv(REFERENCE_OVERLAP_COLUMNS, overlap_rows),
        reference_overlap=overlap_summary,
        reference_overlap_errors=tuple(overlap_errors),
        store_composition=store_composition,
        inventory_rows=len(inventory_rows),
        included_rows=sum(1 for outcome in outcomes if outcome.included),
        excluded_rows=sum(1 for outcome in outcomes if not outcome.included),
        exclusion_counts=dict(sorted(exclusion_counts.items())),
        ancestry_check=ancestry_check,
        sd_check=sd_check,
        effect_scale_check=effect_scale_check,
        warnings=tuple(warnings),
        quality_checks_tsv=quality_checks_tsv,
        quality_checks=quality_check_summary,
        analysis_targets_tsv=_render_tsv(ANALYSIS_TARGETS_COLUMNS, targets) if targets else "",
        acquisition_evidence=_built_regions(acquisition_evidence or {}, outcomes),
    )


def _built_regions(evidence: Mapping[str, str], outcomes: Iterable[AnalysisOutcome]) -> dict[str, str]:
    """The evidence with the regions of the Analyses that are built: the engine refuses ``--regions``
    that name one it is not given. The filter's counts keep a row for every Analysis.
    """
    name = ACQUISITION_EVIDENCE_SIDECARS["sparse_regions"]
    carried = dict(evidence)
    if name in carried:
        excluded = {outcome.row.analysis_id for outcome in outcomes if not outcome.included}
        head, *lines = carried[name].splitlines(True)
        carried[name] = "".join([head, *(line for line in lines if line.split("\t", 1)[0] not in excluded)])
    return carried


def increment_analyses_columns(
    parent: Sequence[str], outcomes: Sequence[AnalysisOutcome], rows: Sequence[Mapping[str, str]]
) -> tuple[str, ...]:
    """An Increment's ``analyses.tsv`` header: its parent's, exactly (ADR 0045 §2, #618).

    An optional column the parent has and these rows leave blank is kept, blank;
    one these rows need and the parent lacks is refused, never dropped, unless it
    is one a parent older than it gains last, its own rows at that column's
    default (``ogstores.increment.first_use_columns``).
    """
    missing = [column for column in analyses_columns(outcomes, rows) if column not in parent]
    if set(missing) <= FIRST_USE_ROW_COLUMNS.keys():
        return (*parent, *(column for column in FIRST_USE_ROW_COLUMNS if column in missing))
    if missing:
        raise CandidateError(
            f"the Increment's Analyses need analyses.tsv column(s) {missing}, which the parent bundle's "
            "analyses.tsv does not have; an Increment's columns are the bundle's (ADR 0045 §2)"
        )
    return tuple(parent)


def analyses_columns(
    outcomes: Sequence[AnalysisOutcome], rows: Sequence[Mapping[str, str]]
) -> tuple[str, ...]:
    """``ANALYSES_COLUMNS``, and the optional columns this release has (#300)."""
    present = set()
    if any(outcome.metadata.targeted for outcome in outcomes):
        present.update(TARGET_ANALYSES_COLUMNS)
    if any(row[column] for row in rows for column in CONTEXT_ANALYSES_COLUMNS):
        present.update(CONTEXT_ANALYSES_COLUMNS)
    if any(row.get("sample_size_column_exclusion_reason") for row in rows):
        present.add("sample_size_column_exclusion_reason")
    if any(row.get(EAF_SOURCE_COLUMN) for row in rows):
        present.add(EAF_SOURCE_COLUMN)
    return ANALYSES_COLUMNS + tuple(column for column in OPTIONAL_ANALYSES_COLUMNS if column in present)


def _quality_check_tables(
    outcomes: Sequence[AnalysisOutcome], config: CandidateConfiguration
) -> tuple[str, dict[str, CheckSummary]]:
    """The Quality Check sidecar and its ``validation.yaml`` summary (#285).

    The columns come from the checks the policy applied, which every outcome
    carries in the same order; with no outcomes they are the registry's.
    """
    declared = (
        quality_checks.declared_checks(outcomes[0].check_results)
        if outcomes
        else quality_checks.checks()
    )
    for outcome in outcomes:
        if quality_checks.declared_checks(outcome.check_results) != declared:
            raise CandidateError(
                f"internal error: {outcome.analysis_id} carries Quality Check results "
                f"for a different check set than {[check.name for check in declared]}"
            )
    rows = [
        quality_checks.sidecar_row(
            outcome.store_analysis_id,
            outcome.included,
            outcome.exclusion_reason,
            outcome.check_results,
        )
        for outcome in outcomes
    ]
    summary = quality_checks.summarise(
        [
            quality_checks.Decided(
                outcome.included, outcome.exclusion_reason, outcome.check_results
            )
            for outcome in outcomes
        ],
        config.quality_check_overrides,
    )
    return _render_tsv(quality_checks.sidecar_columns(declared), rows), summary


def _store_composition(
    outcomes: Sequence[AnalysisOutcome], config: CandidateConfiguration
) -> dict[str, Any]:
    """Summarise MAF-filtered admission for the shared Store (issue #203).

    ``unfiltered_*`` counts the Analyses whose emitted ``maf_threshold`` is
    literal ``NaN`` -- those included despite no applied MAF floor, and those
    routed out by the ``not_maf_filtered`` gate. The off-reference row sums use
    :func:`_off_reference_sum`, which never treats absence as zero.
    """
    unfiltered_included = [
        outcome for outcome in outcomes if outcome.included and not outcome.maf_filtered
    ]
    routed = [
        outcome
        for outcome in outcomes
        if not outcome.included and outcome.exclusion_reason == "not_maf_filtered"
    ]
    return {
        "require_maf_filtered": config.require_maf_filtered,
        "maf_floor": config.maf_threshold,
        "unfiltered_included": len(unfiltered_included),
        "unfiltered_included_off_reference_rows": _off_reference_sum(
            unfiltered_included, config
        ),
        "unfiltered_routed": len(routed),
        "unfiltered_routed_off_reference_rows": _off_reference_sum(routed, config),
    }


def _off_reference_sum(
    outcomes: Sequence[AnalysisOutcome], config: CandidateConfiguration
) -> int | None:
    """Sum off-reference build-eligible rows, or ``None`` when it is not knowable.

    The resolver must have measured against a Variant Reference
    (:func:`resolver_variant_reference`) and every
    counted Analysis must carry a valid non-negative integer
    ``build_eligible_rows_off_variant_reference``; absence is never summed as
    zero. With zero counted Analyses and a declared axis the sum is a definite
    ``0``.
    """
    if not resolver_variant_reference(config):
        return None
    total = 0
    for outcome in outcomes:
        diagnostics = record_section(outcome.record, "diagnostics")
        off = diagnostics.get("build_eligible_rows_off_variant_reference")
        if type(off) is not int or off < 0:
            return None
        total += off
    return total


def _store_composition_warnings(composition: Mapping[str, Any]) -> list[str]:
    """The Store-composition review warnings (issue #203), from its summary."""
    warnings: list[str] = []
    routed = composition["unfiltered_routed"]
    if routed:
        warnings.append(
            f"{routed} Analysis/Analyses had no MAF floor applied and were excluded "
            "from this shared Store as not_maf_filtered (#203); see "
            "sidecars/exclusions.tsv"
        )
    unfiltered_included = composition["unfiltered_included"]
    if (
        not composition["require_maf_filtered"]
        and composition["maf_floor"] is not None
        and unfiltered_included
    ):
        warnings.append(
            f"{unfiltered_included} included Analysis/Analyses had no MAF floor "
            "applied, so their off-reference rows enter the shared variant axis "
            "unfiltered (#203); see store_composition in validation.yaml"
        )
    return warnings


def _reference_overlap(
    outcomes: Sequence[AnalysisOutcome], config: CandidateConfiguration
) -> tuple[list[dict[str, str]], dict[str, Any], list[str]]:
    """Summarise the post-INFO reference overlap that decides projected overflow.

    The denominator is an Analysis's **build-eligible** rows after any declared
    INFO filter (`build_eligible_rows`, stores #175) whenever its resolver record
    carries those diagnostics; only a record without them falls back to the
    legacy pre-INFO ``rows_read`` / ``variant_reference_rows_matched`` counts. A
    zero build-eligible denominator is unavailable, never a fabricated zero
    off-axis share. The ancestry scan can stop before the physical SD scan, so a
    row without a successful scan is an explicit missing measurement. Only
    build-included Analyses contribute to projected overflow.
    """
    axis = resolver_variant_reference(config) or ""
    rows: list[dict[str, str]] = []
    measured: list[tuple[str, int, int, str]] = []
    ancestry_measured: list[tuple[str, int, int]] = []
    missing: list[str] = []
    for outcome in outcomes:
        diagnostics = record_section(outcome.record, "diagnostics")
        ancestry_n = diagnostics.get("ancestry_rows_read", diagnostics.get("rows_read"))
        ancestry_matched = diagnostics.get("ancestry_reference_rows_matched")
        total = diagnostics.get("rows_read")
        axis_matched = diagnostics.get("variant_reference_rows_matched")
        eligible_total = diagnostics.get("build_eligible_rows")
        eligible_on = diagnostics.get("build_eligible_rows_on_variant_reference")
        eligible_off = diagnostics.get("build_eligible_rows_off_variant_reference")
        success = (outcome.record or {}).get("status") == "success"

        def count(value: Any, denominator: Any) -> bool:
            return (type(value) is int and type(denominator) is int
                    and denominator > 0 and 0 <= value <= denominator)

        anc_valid = success and count(ancestry_matched, ancestry_n)
        axis_valid = success and count(axis_matched, total)
        # A record "carries" the post-INFO diagnostics when build_eligible_rows
        # is an int; its on/off split is valid only when it partitions that count.
        eligible_carried = success and type(eligible_total) is int and eligible_total >= 0
        eligible_valid = (
            eligible_carried
            and count(eligible_on, eligible_total)
            and count(eligible_off, eligible_total)
            and eligible_on + eligible_off == eligible_total
        )
        fingerprints = record_section(outcome.record, "fingerprints")
        row = {
            "analysis_id": outcome.store_analysis_id,
            "ancestry_reference_id": str(fingerprints.get("ancestry_reference_id") or ""),
            "ancestry_rows_scanned": str(ancestry_n) if success and type(ancestry_n) is int and ancestry_n >= 0 else "",
            "ancestry_rows_matched": str(ancestry_matched) if anc_valid else "",
            "ancestry_reference_rate": _float_or_empty(ancestry_matched / ancestry_n) if anc_valid else "",
            "variant_reference": axis,
            "rows_scanned": str(total) if success and type(total) is int and total >= 0 else "",
            "variant_reference_rows_matched": str(axis_matched) if axis and axis_valid else "",
            "variant_reference_rate": _float_or_empty(axis_matched / total) if axis and axis_valid else "",
            "build_eligible_rows": str(eligible_total) if eligible_carried else "",
            "build_eligible_rows_on_variant_reference": str(eligible_on) if axis and eligible_valid else "",
            "build_eligible_rows_off_variant_reference": str(eligible_off) if axis and eligible_valid else "",
            "build_eligible_rate": _float_or_empty(eligible_on / eligible_total) if axis and eligible_valid and eligible_total > 0 else "",
            "stop_reason": str(diagnostics.get("stop_reason") or ""),
            "exclude_from_build": "" if outcome.included else "true",
        }
        rows.append(row)
        if anc_valid:
            ancestry_measured.append((outcome.analysis_id, ancestry_n, ancestry_matched))
        if outcome.included:
            if not anc_valid:
                missing.append(outcome.analysis_id)
            elif axis:
                if eligible_carried:
                    # Prefer the post-INFO denominator; a carried-but-unusable
                    # (for example zero-eligible) count is missing, never a
                    # silent fallback to pre-INFO rows.
                    if eligible_valid and eligible_total > 0:
                        measured.append(
                            (outcome.analysis_id, eligible_total, eligible_on, "build_eligible_rows")
                        )
                    else:
                        missing.append(outcome.analysis_id)
                elif axis_valid:
                    measured.append(
                        (outcome.analysis_id, total, axis_matched, "legacy_rows_read")
                    )
                else:
                    missing.append(outcome.analysis_id)

    errors: list[str] = []
    if missing:
        errors.append("reference overlap missing or invalid for included Analyses: "
                      + ", ".join(missing[:10]))
    bases = sorted({basis for _, _, _, basis in measured})
    basis = bases[0] if len(bases) == 1 else ("mixed" if bases else None)
    summary: dict[str, Any] = {
        "low_overlap_threshold": LOW_OVERLAP_RATE,
        "max_off_reference_share": MAX_OFF_REFERENCE_SHARE,
        "included_measured": len(measured) if axis else sum(
            outcome.included and bool(rows[index]["ancestry_reference_rate"])
            for index, outcome in enumerate(outcomes)
        ),
        "ancestry_median_rate": None,
        "ancestry_p05_rate": None,
        "ancestry_low_overlap_analyses": [],
        "median_rate": None,
        "p05_rate": None,
        "p10_rate": None,
        "low_overlap_count": 0,
        "low_overlap_analyses": [],
        "projected_off_reference_share": None,
        "projected_off_reference_basis": None,
        "worst_contributors": [],
    }
    if ancestry_measured:
        ancestry_rates = sorted(matches / scanned for _, scanned, matches in ancestry_measured)
        summary["ancestry_median_rate"] = statistics.median(ancestry_rates)
        summary["ancestry_p05_rate"] = ancestry_rates[int((len(ancestry_rates) - 1) * .05)]
        summary["ancestry_low_overlap_analyses"] = sorted(
            aid for aid, scanned, matches in ancestry_measured
            if matches / scanned < LOW_OVERLAP_RATE
        )
    if axis and measured:
        rates = sorted(matches / scanned for _, scanned, matches, _ in measured)
        low = sorted(aid for aid, scanned, matched, _ in measured if matched / scanned < LOW_OVERLAP_RATE)
        total_scanned = sum(scanned for _, scanned, _, _ in measured)
        total_matched = sum(matches for _, _, matches, _ in measured)
        off_share = (total_scanned - total_matched) / total_scanned
        contributors = sorted(measured, key=lambda item: (-(item[1] - item[2]), item[0]))
        summary.update(
            median_rate=statistics.median(rates),
            p05_rate=rates[int((len(rates) - 1) * .05)],
            p10_rate=rates[int((len(rates) - 1) * .10)],
            low_overlap_count=len(low), low_overlap_analyses=low,
            projected_off_reference_share=off_share,
            projected_off_reference_basis=basis,
            worst_contributors=[aid for aid, _, _, _ in contributors[:10]],
        )
        if off_share > MAX_OFF_REFERENCE_SHARE:
            errors.append(
                f"projected off-reference share {off_share:.1%} exceeds {MAX_OFF_REFERENCE_SHARE:.0%} "
                f"(denominator basis: {basis}); "
                "worst contributors: " + ", ".join(summary["worst_contributors"])
            )
    if not axis:
        summary["median_rate"] = summary["ancestry_median_rate"]
        summary["p05_rate"] = summary["ancestry_p05_rate"]
        summary["low_overlap_analyses"] = summary["ancestry_low_overlap_analyses"]
        summary["low_overlap_count"] = len(summary["low_overlap_analyses"])
    return rows, summary, errors


def _analyses_row(
    index: int, outcome: AnalysisOutcome, config: CandidateConfiguration
) -> dict[str, str]:
    row = outcome.row
    resolved = outcome.metadata
    if outcome.included:
        inclusion_reason = "selected_ready_source"
        exclude = ""
    else:
        inclusion_reason = f"excluded: {outcome.exclusion_reason}: {outcome.exclusion_detail}"
        exclude = "true"
    tier = decided_tier(row.analysis_id, config.base.method_tiers[row.study_design], config)
    trait_ontology = resolved.trait_ontology
    if trait_ontology is None:
        raise CandidateError(
            f"{row.analysis_id}: no Trait Ontology Mapping; run "
            "map_candidate_trait_ontologies after verification (#286)"
        )
    return {
        "analysis_index": str(index),
        "analysis_id": outcome.store_analysis_id,
        "source_analysis_id": row.analysis_id,
        "source_label": resolved.source_label or row.trait,
        "analysis_label": resolved.analysis_label or row.trait,
        "trait_ontology_label": trait_ontology.trait_ontology_label,
        "trait_ontology_id": trait_ontology.trait_ontology_id,
        "trait_ontology_mapping_method": str(trait_ontology.method),
        "source_file": row.data_file,
        "source_reader_capability": config.reader_capability,
        "source_url": row.data_url,
        "source_bundle_id": "",
        "downloaded_file": Path(row.data_file).name if row.data_file else "",
        "checksum": row.sha256,
        "checksum_algorithm": "sha256",
        "size_bytes": row.data_bytes,
        # Collection-wide facts: the Analysis's own value, else the release
        # config's default (#287). Neither is ever guessed here.
        "source_genome_build": _or_default(resolved.source_genome_build, config, "source_genome_build"),
        "license": _licence(config, row.analysis_id) or _or_default(resolved.license, config, "license"),
        "publication_doi": _or_default(resolved.publication_doi, config, "publication_doi"),
        "publication_pmid": resolved.publication_pmid or row.publication_pmid,
        "consortium": _or_default(resolved.consortium, config, "consortium"),
        "first_author": resolved.first_author,
        "source_ancestry_label": resolved.source_ancestry_label,
        "assigned_ancestry": outcome.assigned_ancestry,
        "ancestry_assignment_method": outcome.ancestry_assignment_method,
        "original_effect_scale": original_effect_scale(row.analysis_id, resolved, tier, config),
        "original_sd": outcome.original_sd,
        "original_sd_method": outcome.original_sd_method,
        "stored_effect_scale": outcome.stored_effect_scale,
        "sample_size_kind": tier.sample_size_kind,
        "sample_size_scope": str(config.defaults.get("sample_size_scope", "analysis_level")),
        "sample_size": outcome.sample_size,
        "n_cases": outcome.n_cases,
        "n_controls": outcome.n_controls,
        "analysis_group_id": (
            resolved.analysis_group_id
            or str(config.defaults.get("analysis_group_id", ""))
        ),
        "info_score_threshold": outcome.info_score_threshold,
        "imputation_score_column": outcome.info_score_column,
        "imputation_score_kind": outcome.info_score_kind,
        "imputation_score_provenance": outcome.info_score_provenance,
        "maf_threshold": outcome.maf_threshold,
        "p_value_test": _p_value_test(row, config, resolved),
        "sample_size_column_exclusion_reason": config.sample_size_column_exclusions.get(
            row.analysis_id, ""
        ),
        EAF_SOURCE_COLUMN: outcome.eaf_source,
        "inclusion_reason": inclusion_reason,
        "exclude_from_build": exclude,
        "trait_chr": resolved.target_chromosome,
        "trait_bp": resolved.target_start,
        "tissue": _or_default(resolved.tissue, config, "tissue"),
        "context": _or_default(resolved.context, config, "context"),
        "mhc": resolved.target_mhc,
        "target_resolution_method": resolved.target_resolution_method,
        "n_target_rows": resolved.target_rows,
    }


def _effect_consistency_refused(record: Mapping[str, Any]) -> bool:
    """Whether the record's own measurement says the resolver refused the effect (opengwasdb#510)."""
    measured = (record.get("diagnostics") or {}).get("effect_consistency")
    return isinstance(measured, Mapping) and measured.get("refused") is True


def _or_default(value: str, config: CandidateConfiguration, key: str) -> str:
    """An Analysis's own value, or the release config's collection-wide default."""
    return value or str(config.defaults.get(key, ""))


def _reviewed_direction(outcome: AnalysisOutcome, config: CandidateConfiguration) -> DirectionCheck | None:
    """The direction check that decided a panel-filled Analysis's ``eaf_orientation`` finding, or ``None``."""
    if outcome.eaf_source != REFERENCE_PANEL_EAF_SOURCE:
        return None
    check = config.direction_checks.get(outcome.analysis_id)
    found = next((f for f in outcome.check_results
                  if f.check is not None and f.check.name == "eaf_orientation"), None)
    if check is None or found is None or found.reason == "orientation_unreviewed" or "(reviewed:" not in found.measured:
        return None
    return check


def _ancestry_row(
    outcome: AnalysisOutcome, config: CandidateConfiguration
) -> dict[str, str]:
    record = outcome.record
    ancestry = record_section(record, "ancestry")
    row: dict[str, str] = {name: "" for name in ANCESTRY_SIDECAR_COLUMNS}
    row["analysis_id"] = outcome.store_analysis_id
    row["source_analysis_id"] = outcome.analysis_id
    row["source_ancestry_label"] = outcome.metadata.source_ancestry_label
    row["assigned_ancestry"] = outcome.assigned_ancestry
    row["ancestry_assignment_method"] = outcome.ancestry_assignment_method
    if record is None:
        row["gate_reason"] = "resolution_failed"
        row["ancestry_notes"] = "no resolver record"
        return row
    fingerprints = record.get("fingerprints")
    if isinstance(fingerprints, Mapping):
        row["ancestry_reference_id"] = str(fingerprints.get("ancestry_reference_id") or "")
    if record.get("status") != "success":
        row["gate_reason"] = "resolution_failed"
        row["ancestry_notes"] = str(record.get("error") or "controlled_failure")
        return row
    if not ancestry:
        row["gate_reason"] = "no_ancestry_result"
        return row
    row["af_overlap"] = _int_or_empty(ancestry.get("af_overlap"))
    row["dominant_superpop"] = str(ancestry.get("dominant_superpop") or "")
    row["dominant_proportion"] = _float_or_empty(ancestry.get("dominant_proportion"))
    row["runner_up_margin"] = _float_or_empty(ancestry.get("runner_up_margin"))
    row["nnls_residual"] = _float_or_empty(ancestry.get("residual"))
    row["gate_reason"] = str(ancestry.get("gate_reason") or "")
    row["eaf_orientation"] = str(ancestry.get("eaf_orientation") or "")
    row["eaf_orientation_r"] = _float_or_empty(ancestry.get("eaf_orientation_r"))
    reviewed = _reviewed_direction(outcome, config)
    if reviewed is not None:
        # A panel-filled Analysis's direction is its reviewed comparison's, never the engine's
        # ``unverified`` (ADR 0046 §8): the correlation is with the study it was compared with.
        row["eaf_orientation"] = reviewed.eaf_orientation
        row["eaf_orientation_r"] = reviewed.correlation
        row["ancestry_notes"] = (
            f"direction unverified: agrees only with a related trait, {reviewed.compared_with} ({reviewed.source})"
            if reviewed.outcome == "related_only"
            else f"direction reviewed against {reviewed.compared_with} ({reviewed.source})" if reviewed.compared_with
            else f"direction unverified: {reviewed.reason} ({reviewed.source})"
        )
    if outcome.assigned_ancestry:
        row["source_assigned_mismatch"] = (
            "false" if outcome.assigned_ancestry == config.target_ancestry else "true"
        )
    elif outcome.included:
        row["ancestry_notes"] = (
            "multi-ancestry Selection: measured ancestry recorded, never assigned (#290)"
            if config.target_ancestry == quality_checks.MULTI_ANCESTRY_SELECTION
            else "kept unassigned by release_policy.keep_unassigned_ancestry_as_warning (#290)"
        )
    composition = ancestry.get("superpop_composition")
    if isinstance(composition, Mapping):
        for superpop in SUPERPOPULATIONS:
            row[f"ancestry_prop_{superpop}"] = _float_or_empty(composition.get(superpop))
    return row


def _sd_row(
    outcome: AnalysisOutcome,
    config: CandidateConfiguration,
    index_summary: Mapping[str, Any],
) -> dict[str, str]:
    record = outcome.record
    pheno = record_section(record, "phenotype_sd")
    row: dict[str, str] = {name: "" for name in SD_ESTIMATION_SIDECAR_COLUMNS}
    row["analysis_id"] = outcome.store_analysis_id
    row["source_analysis_id"] = outcome.analysis_id
    row["original_sd_method"] = outcome.original_sd_method
    row["maf_min"] = str(config.effect_scale_block.get("maf_min", ""))
    row["maf_max"] = str(config.effect_scale_block.get("maf_max", ""))
    version = index_summary.get("opengwasdb_version")
    git_hash = index_summary.get("opengwasdb_git_hash")
    row["estimator_version"] = (
        f"opengwasdb@{git_hash}" if git_hash else (f"opengwasdb:{version}" if version else "")
    )

    if outcome.stored_effect_scale in NON_QUANTITATIVE_EFFECT_SCALES:
        row["status"] = "skipped"
        row["skip_reason"] = "non_quantitative_effect_scale"
        row["sd_notes"] = "case-control effect scale; phenotype-SD estimation not applicable"
        return row

    if record is None or record.get("status") != "success":
        row["status"] = "failed"
        row["sd_notes"] = str((record or {}).get("error") or "no resolver record")
        return row

    status = str(pheno.get("status") or "").strip()
    reason = str(pheno.get("reason") or "").strip()
    row["skip_reason"] = reason
    row["af_source"] = _af_source(outcome.original_sd_method)
    row["ancestry_reference_id"] = str(pheno.get("reference_id") or "")
    row["n_variants_considered"] = _int_or_empty(pheno.get("n_evidence_considered"))
    row["n_variants_retained"] = _int_or_empty(pheno.get("n_estimate_inputs"))
    if status == "estimated":
        estimate = pheno.get("estimate")
        if isinstance(estimate, Mapping):
            row["original_sd"] = _float_or_empty(estimate.get("sd"))
            row["implied_sd_median"] = _float_or_empty(estimate.get("sd"))
            row["sd_dispersion"] = _float_or_empty(estimate.get("dispersion"))
            row["sd_notes"] = str(estimate.get("notes") or "")
            dispersion = estimate.get("dispersion")
            dispersion_max = float(config.effect_scale_block.get("dispersion_max", 0.5) or 0.5)
            if dispersion is not None and float(dispersion) > dispersion_max:
                row["status"] = "warning"
            else:
                row["status"] = "passed"
            row["original_sd_method"] = str(estimate.get("method") or outcome.original_sd_method)
        else:
            row["status"] = "failed"
            row["sd_notes"] = "estimated phenotype SD but no estimate payload"
        return row
    if status == "skipped":
        row["status"] = "skipped"
        row["sd_notes"] = f"skipped: {reason or 'unspecified'}"
        decision = config.effect_scale_decisions.get(outcome.analysis_id)
        if decision is not None and decision.declared_standardised:
            # Who declared it, and what its SEs imply, so a reader never takes the cells for an estimate (#647).
            low, high = DECLARED_SD_BAND
            implied = decision.implied_sd or f"an SD within ({low:g}, {high:g})"
            row["sd_notes"] = (f"already per SD of the trait, as release_policy.effect_scale_decisions declares "
                               f"({decision.source}); its SEs imply {implied}, which nothing divides by")
        return row
    row["status"] = "failed"
    row["sd_notes"] = f"unavailable: {reason or 'unspecified'}"
    return row


def _af_source(original_sd_method: str) -> str:
    if original_sd_method == "estimated_from_source_maf":
        return "source"
    if original_sd_method == "estimated_from_reference_maf":
        return "reference"
    return ""


def _exclusion_row(outcome: AnalysisOutcome) -> dict[str, str]:
    record_status = str((outcome.record or {}).get("status") or "missing")
    return {
        "analysis_id": outcome.store_analysis_id,
        "source_analysis_id": outcome.analysis_id,
        "study_design": outcome.row.study_design,
        "category": controlled_exclusion_categories()[outcome.exclusion_reason],
        "reason": outcome.exclusion_reason,
        "detail": outcome.exclusion_detail,
        "resolver_status": record_status,
        "exclude_from_build": "true",
    }


def _derive_checks(
    outcomes: Sequence[AnalysisOutcome],
    sd_rows: Sequence[Mapping[str, str]],
    exclusion_counts: Mapping[str, int],
    duplicate_membership: Mapping[str, str],
    config: CandidateConfiguration,
) -> tuple[str, str, str, list[str]]:
    """Derive the validation checks and warnings from the decided outcomes."""
    warnings: list[str] = []
    ancestry_problem = (
        exclusion_counts.get("ancestry_unassigned", 0)
        + exclusion_counts.get("ancestry_not_eur", 0)
        + exclusion_counts.get("orientation_failure", 0)
    )
    source_trusted = sum(
        1
        for outcome in outcomes
        if outcome.included and outcome.ancestry_assignment_method == SOURCE_TRUSTED_NO_AF
    )
    # #290: an Analysis kept unassigned by the release's opt-in. A
    # multi-ancestry Selection leaves every included Analysis unassigned on
    # purpose, which is not a warning.
    multi_ancestry = config.target_ancestry == quality_checks.MULTI_ANCESTRY_SELECTION
    kept_unassigned = sum(
        1
        for outcome in outcomes
        if outcome.included
        and outcome.ancestry_assignment_method == "unassigned"
        and not multi_ancestry
    )
    ancestry_check = (
        "passed"
        if ancestry_problem == 0 and source_trusted == 0 and kept_unassigned == 0
        else "passed_with_warnings"
    )
    if kept_unassigned:
        warnings.append(
            f"{kept_unassigned} included Analysis/Analyses have no measured Assigned Ancestry "
            "and are kept unassigned by release_policy.keep_unassigned_ancestry_as_warning "
            "(#290); see sidecars/quality_checks.tsv"
        )
    if source_trusted:
        warnings.append(
            f"{source_trusted} included Analysis/Analyses come from files that give no allele frequency for some or all variants, so their "
            "Assigned Ancestry is the Source Metadata Table's super-population "
            f"({SOURCE_TRUSTED_NO_AF}, #287); see sidecars/quality_checks.tsv"
        )
    if ancestry_problem:
        warnings.append(
            f"{ancestry_problem} Analysis/Analyses excluded by ancestry policy "
            "(unassigned, non-target, or orientation failure); see sidecars/exclusions.tsv"
        )

    sd_problem = (
        exclusion_counts.get("sd_no_reference_resource_for_ancestry", 0)
        + exclusion_counts.get("sd_no_qualifying_evidence", 0)
        + exclusion_counts.get("sd_no_usable_sample_size", 0)
        + exclusion_counts.get("sd_failed", 0)
    )
    included_warnings = sum(
        1
        for outcome, row in zip(outcomes, sd_rows)
        if outcome.included and row.get("status") == "warning"
    )
    included_failures = sum(
        1
        for outcome, row in zip(outcomes, sd_rows)
        if outcome.included and row.get("status") == "failed"
    )
    if included_failures:
        sd_check = "failed"
    elif sd_problem or included_warnings:
        sd_check = "passed_with_warnings"
    else:
        sd_check = "passed"
    if included_failures:
        warnings.append(
            f"{included_failures} included Analysis/Analyses have a failed SD estimate; "
            "review sidecars/sd_estimation.tsv before acceptance"
        )
    if sd_problem:
        warnings.append(
            f"{sd_problem} quantitative Analysis/Analyses had no usable phenotype SD "
            "and were excluded; see sidecars/sd_estimation.tsv"
        )
    if included_warnings:
        warnings.append(
            f"{included_warnings} included Analysis/Analyses have a high-dispersion SD "
            "estimate; see sidecars/sd_estimation.tsv"
        )

    resolution_problem = exclusion_counts.get("resolution_failed", 0)
    if resolution_problem:
        warnings.append(
            f"{resolution_problem} Analysis/Analyses failed resolution and were excluded; "
            "see sidecars/exclusions.tsv"
        )
    metadata_problem = exclusion_counts.get("missing_sample_size", 0) + exclusion_counts.get(
        "missing_case_control_counts", 0
    )
    if metadata_problem:
        warnings.append(
            f"{metadata_problem} Analysis/Analyses had incomplete resolved metadata and were "
            "excluded; see sidecars/exclusions.tsv"
        )
    if duplicate_membership:
        groups = sorted(set(duplicate_membership.values()))
        warnings.append(
            f"{len(groups)} duplicate-content group(s) surfaced for review, not collapsed: "
            + "; ".join(groups)
        )
    return ancestry_check, sd_check, sd_check, warnings


# ---------------------------------------------------------------------------
# Bundle documents
# ---------------------------------------------------------------------------


def render_build_yaml(store_id: str, config: CandidateConfiguration) -> dict[str, Any]:
    """Render the Build Recipe as the emitter's ``build.yaml`` document.

    A qualified, active completion reference puts both phases in the Store's own
    bundle (ADR 0037): the `build` block exactly as an Observed-Only release
    declares it, so completing a published Store schedules no rebuild, then the
    `complete` block, with `completion_state: reference_completed` and no
    `derived_from`. A reference short of that changes nothing: the same recipe,
    Observed-Only, with the reason recorded in `release.yaml` and
    `validation.yaml`.

    The recipe is a registry fact plus ``opengwasdb`` flags; it carries no
    artifact root (issue #126) and names a subcommand, never an import path
    (ADR 0023).
    """
    complete = completion_block(config.completion)
    document = {
        "store_id": store_id,
        "layout": config.layout,
        "completion_state": "reference_completed" if complete else "observed_only",
        "build": {
            "command": config.build_command,
            "options": dict(config.build_options),
        },
        # The completion phase follows the build in the same bundle (ADR 0037).
        # `post` serves both; `complete-dense` builds the Top-Hit Index inline,
        # so the planner gives the completion phase no `top_hits` step.
        **({"complete": complete} if complete else {}),
        "post": dict(config.post) or {"top_hits": False, "overview": True},
    }
    # Dense and Hybrid releases declare the maintained hm3 Indexed Variant
    # Subset by default (stores #210). ``None`` is a Ragged release, which emits
    # no key at all; ``[]`` is a Dense/Hybrid release's reviewed opt-out.
    if config.indexed_subsets is not None:
        document["indexed_subsets"] = [dict(entry) for entry in config.indexed_subsets]
    # The table a later Hybrid completion is given as --not-imputed (#618), bound by
    # checksum so a table changed, dropped or added after generation is refused.
    if config.not_imputed:
        document[NOT_IMPUTED_KEY] = {
            "sha256": hashlib.sha256(render_not_imputed(config.not_imputed)).hexdigest()
        }
    # The Column Map the release reads through, by name and checksum (#292); a
    # carried map also names its file, which the emitter writes under column_maps/.
    binding = column_map_binding(config)
    if binding is not None:
        document["column_map"] = {
            key: value
            for key, value in (("name", binding.name), ("sha256", binding.sha256), ("file", binding.file))
            if value is not None
        }
    return document


def besd_source_snapshot(
    config: CandidateConfiguration, manifest_rows: Sequence[ResolverRow]
) -> dict[str, Any]:
    """The ``source_snapshot`` keys ``build-ragged-besd`` reads: the file set or sets, and their build.

    ``ogstores.plan`` takes the BESD files from ``source_snapshot``
    (``ogstores.besd_sources``; they are a bundle fact, not derived from the
    artifact root), and ``bundle.check`` requires them. Every Analysis of a
    release reads the one file set, unless the config names several in
    ``build.besd_file_sets`` (#742). The build is the recipe's own
    ``source-build`` (#291). Empty for any other build command.
    """
    if config.build_command != besd_sources.BESD_COMMAND:
        return {}
    build = str(config.build_options.get("source-build") or "")
    if not build:
        raise CandidateError("build-ragged-besd needs the build option 'source-build' (the source's build)")
    table = config.base.build.besd_file_sets
    if table is None:
        prefixes = sorted({row.source_file for row in manifest_rows})
        if len(prefixes) != 1:
            raise CandidateError(
                f"build-ragged-besd reads one BESD file set unless build.{besd_sources.FILE_SETS_KEY} names "
                f"several; the selected Analyses name {len(prefixes)}: {', '.join(prefixes[:5]) or '(none)'}"
            )
        return {besd_sources.PREFIX_KEY: prefixes[0], "source_genome_build": build}
    sets, acquired = _acquired_file_sets(table, config.base.inventory_provenance_path)
    snapshot = {besd_sources.FILE_SETS_KEY: sets, "source_genome_build": build}
    if problems := besd_sources.problems(snapshot, config.build_options):
        raise CandidateError(f"{table}: {'; '.join(problems)}")
    tissues = {entry[besd_sources.PREFIX_KEY]: entry["tissue"] for entry in snapshot[besd_sources.FILE_SETS_KEY]}
    # The engine builds every probe of a file set, and refuses a manifest without one of them.
    used = Counter(row.source_file for row in manifest_rows)
    if used != acquired:
        raise CandidateError(
            f"the selected Analyses are not every Analysis of the BESD file sets {table} names: "
            + "; ".join(f"{prefix} has {acquired.get(prefix, 0)}, {used[prefix]} selected"
                        for prefix in sorted({*used, *acquired}) if used[prefix] != acquired.get(prefix, 0))[:1000]
        )
    # The engine names each Analysis so, and finds its row in the manifest by that name.
    separator = besd_sources.id_separator(config.build_options)
    misnamed = [
        row.analysis_id for row in manifest_rows
        if row.analysis_id != f"{row.source_probe_id}{separator}{tissues[row.source_file]}"
    ]
    if misnamed:
        raise CandidateError(
            f"{len(misnamed)} Analysis id(s) are not <probe>{separator}<tissue> of their file set in {table}: "
            + ", ".join(misnamed[:5])
        )
    return snapshot


def _acquired_file_sets(table: Path, provenance_path: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The file sets a config's table names, with the checksums acquisition read, and how many Analyses each has.

    The table must be the one acquisition read. One that named another tissue's indel table would
    build a Store with indels the wrong way round and nothing else amiss.
    """
    sets = _besd_file_sets(table)
    try:
        run = frozen_pass_lineage(provenance_path)
        manifest = load_provenance(provenance_path)["acquisition_manifest"]["original"]["sha256"]
    except InventoryError as exc:
        raise CandidateError(str(exc)) from exc
    acquired = run.get("file_sets") or []
    if run.get("sha256") != manifest or [
        {key: entry[key] for key in besd_sources.COLUMNS if key in entry} for entry in acquired
    ] != sets:
        raise CandidateError(f"{table} is not the table of BESD file sets the Acquisition Manifest was written from")
    return (
        [{**named, besd_sources.SHA256_KEY: entry[besd_sources.SHA256_KEY]} for named, entry in zip(sets, acquired)],
        {entry[besd_sources.PREFIX_KEY]: entry["analyses"] for entry in acquired},
    )


def _besd_file_sets(table: Path) -> list[dict[str, str]]:
    """The file sets a config's table names, a blank indel table left out."""
    try:
        with record_files.open_text(table) as handle:
            rows = list(csv.DictReader(handle, delimiter="\t", strict=True))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise CandidateError(f"cannot read the BESD file sets {table}: {exc}") from exc
    if any(None in row or None in row.values() for row in rows):
        raise CandidateError(f"{table}: a row's cells are not one for each column")
    return [{key: value for key, value in row.items() if value or key in besd_sources.REQUIRED_COLUMNS} for row in rows]


def render_column_maps(config: CandidateConfiguration) -> dict[str, bytes]:
    """The Column Map a bundle carries under ``column_maps/``: empty for a built-in or none."""
    binding = column_map_binding(config)
    if binding is None or binding.file is None:
        return {}
    data = Path(str(config.base.column_map_path)).read_bytes()
    if hashlib.sha256(data).hexdigest() != binding.sha256:
        raise CandidateError(f"Column Map {config.base.column_map_path} changed while it was rendered")
    return {binding.file: data}


def render_release_yaml(
    *,
    store_id: str,
    config: CandidateConfiguration,
    tables: CandidateTables,
    created_at: str,
    inventory_sha256: str,
    preflight_report: Path,
    index_summary: Mapping[str, Any],
    generator_version: str,
    resolver_receipt_path: Path | None = None,
    resolver_receipt_sha256: str | None = None,
    manifest_rows: Sequence[ResolverRow] = (),
) -> dict[str, Any]:
    """Render the candidate ``release.yaml`` identity record as the emitter's document.

    Only identity, lineage, status, creation time, source-snapshot identity, the
    executed command log and prose survive (ADR 0029). The evidence the candidate
    binds -- the frozen inventory's checksum, the preflight report, the successful
    resolution receipt, the #152 policy and the executed resolver argv -- is the
    command log plus prose. The emitter records the command log (#248).
    """
    notes_lines: list[str] = []
    if config.notes.strip():
        notes_lines.append(config.notes.strip())
    notes_lines.append(
        "Candidate status: human review required before acceptance (issue #153). "
        f"{tables.included_rows} included, {tables.excluded_rows} excluded of "
        f"{tables.inventory_rows} frozen inventory rows."
    )
    notes_lines.append(
        "Evidence: frozen Source Inventory "
        f"{config.base.inventory_snapshot_id} (sha256 {inventory_sha256}); "
        f"preflight report {preflight_report}"
        + (
            f"; resolution receipt {resolver_receipt_path} "
            f"(sha256 {resolver_receipt_sha256})"
            if resolver_receipt_path is not None
            else ""
        )
        + "."
    )
    notes_lines.append(
        "Policy: full-reference AF ancestry assignment and source-AF-only quantitative "
        "phenotype-SD estimation (issue #152); case-control rows use log_or/binary_trait; "
        "non-target/unassigned ancestry, orientation failures, unusable source AF and "
        "ordinary resolution failures are controlled exclusions (sidecars/exclusions.tsv)."
    )
    if config.completion is not None:
        reason = blocked_reason(config.completion.reference)
        if reason is None:
            notes_lines.append(
                f"Reference completion (ADR 0037): {config.completion.resource_id} is "
                f"qualification {config.completion.reference['qualification']}, activation "
                f"{config.completion.reference['activation']}; this bundle declares both phases "
                "under this id, with no derived_from: the build phase publishes the Observed-Only "
                "Store and the completion phase replaces it once the Observed-View Check passes."
            )
        else:
            notes_lines.append(
                f"Reference completion (ADR 0037): blocked: {reason}; this bundle is "
                "Observed-Only and declares no complete block."
            )
    if config.require_maf_filtered:
        notes_lines.append(
            "Store composition (#203): this shared Store admits only Analyses whose "
            "rows were MAF-filtered; an included Analysis with no applied MAF floor "
            "is excluded as not_maf_filtered."
        )
    if tables.exclusion_counts:
        notes_lines.append(
            "Exclusions by reason: "
            + ", ".join(f"{reason}={count}" for reason, count in tables.exclusion_counts.items())
        )
    if config.indexed_subsets_opt_out:
        notes_lines.append(
            "Indexed Variant Subsets (#210): the default hm3 Indexed Variant "
            f"Subset is intentionally omitted: {config.indexed_subsets_opt_out}"
        )
    for warning in tables.warnings:
        notes_lines.append(f"Review: {warning}")
    notes = "\n\n".join(notes_lines)

    # The candidate declares what the Store holds, right after the label, from
    # the release config's own declaration (#341, ADR 0040). It is never derived
    # here from the layout or the region policy: a layout's default is exactly
    # the wrong answer opengwasdb#298 removes.
    coverage = getattr(config.base, "association_coverage", None)
    if coverage not in ASSOCIATION_COVERAGES:
        raise CandidateError(
            f"release config {config.base.path} declares no valid association_coverage "
            f"({coverage!r}); the candidate release.yaml must declare one of "
            + ", ".join(ASSOCIATION_COVERAGES)
        )

    document = {
        "store_id": store_id,
        "label": config.label,
        "association_coverage": coverage,
        "access_posture": config.access_posture,
        "status": CANDIDATE_STATUS,
        # Written only for a Trial Store Release: absent means false (#321), so
        # every other release renders exactly as before the key existed.
        **({"trial": True} if config.trial else {}),
        # A shared Hybrid says so on its bundle, with its one ancestry (ADR 0046 §1): the
        # Increment contract reads the bundle, not a config. Absent for every other Store.
        **({"shared_hybrid": shared_hybrid_declaration(config)} if config.base.shared_hybrid else {}),
        "derived_from": None,
        "created_at": created_at,
        "source_snapshot_id": config.base.inventory_snapshot_id,
        "source_snapshot": {
            "inventory_snapshot_id": config.base.inventory_snapshot_id,
            "inventory_tsv_sha256": inventory_sha256,
            "preflight_report": str(preflight_report),
            "resolver_receipt": (
                str(resolver_receipt_path) if resolver_receipt_path is not None else None
            ),
            "resolver_receipt_sha256": resolver_receipt_sha256,
            "resolver_opengwasdb_version": index_summary.get("opengwasdb_version"),
            **besd_source_snapshot(config, manifest_rows),
        },
        "generator": {"version": generator_version},
        "description": config.description,
        "notes": notes,
    }
    return document


def render_validation_yaml(
    *,
    tables: CandidateTables,
    index_summary: Mapping[str, Any],
    validated_at: str,
    validator_name: str,
    trait_ontology_mapping: Mapping[str, Any],
    completion: CompletionRecipe | None = None,
) -> dict[str, Any]:
    """Render the candidate Validation Record as the emitter's ``validation.yaml`` document.

    No Store was built, so every ``observed`` measurement is ``null``: absence is
    recorded, never guessed (issue #135). The checks describe the Phase B
    evidence that does exist. ``trait_ontology_mapping`` is the Trait Ontology
    Mapping run's provenance (#286): the Canonical Trait Mapping Table's
    identity, the method counts and any rejected source terms.

    A declared completion reference is recorded under ``acceptance``, with
    whether it blocks completion (#308, #312): an Observed-Only bundle then says
    which reference blocked it and why.
    """
    status = ("failed" if tables.reference_overlap_errors else
              "passed_with_warnings" if tables.warnings else "passed")
    document: dict[str, Any] = {
        "status": status,
        "validated_at": validated_at,
        "validator": {"name": validator_name, "version": None},
        "build_environment": {
            "opengwasdb_version": index_summary.get("opengwasdb_version"),
            "opengwasdb_commit": index_summary.get("opengwasdb_git_hash"),
        },
        "observed": {
            "format_version": None,
            "n_analyses": None,
            "n_variants": None,
            "n_associations": None,
            "store_bytes": None,
            "build_elapsed_s": None,
            "validate_status": None,
        },
        "checks": {
            "schema": "passed",
            "files": "passed",
            "ancestry": tables.ancestry_check,
            "effect_scale": tables.effect_scale_check,
            "sd_estimation": tables.sd_check,
            "reference_overlap": "failed" if tables.reference_overlap_errors else "passed",
        },
        "reference_overlap": dict(tables.reference_overlap),
        "store_composition": dict(tables.store_composition),
        "quality_checks": {
            name: summary.as_dict() for name, summary in tables.quality_checks.items()
        },
        "trait_ontology_mapping": dict(trait_ontology_mapping),
        "reports": {
            "source_readiness": "sidecars/source_readiness.tsv",
            "ancestry": "sidecars/ancestry.tsv",
            "sd_estimation": "sidecars/sd_estimation.tsv",
            "exclusions": "sidecars/exclusions.tsv",
            "reference_overlap": "sidecars/reference_overlap.tsv",
            "quality_checks": "sidecars/quality_checks.tsv",
        }
        | ({"analysis_targets": "sidecars/analysis_targets.tsv"} if tables.analysis_targets_tsv else {})
        | {name.removesuffix(".tsv"): f"sidecars/{name}" for name in sorted(tables.acquisition_evidence)},
        "warnings": list(tables.warnings),
        "errors": list(tables.reference_overlap_errors),
    }
    if completion is not None:
        document["acceptance"] = completion_acceptance(completion)
    return document


# ---------------------------------------------------------------------------
# Generation checks before emitting
# ---------------------------------------------------------------------------


def validate_candidate_analyses(analyses_tsv: str) -> list[str]:
    """Validate the emitted ``analyses.tsv`` against the pinned OpenGWASDB schema.

    ``bundle.check()`` tolerates blank required values for a candidate release;
    this workflow deliberately does not, so a required value left blank on an
    included row fails here instead of being suppressed. Excluded audit rows are
    dropped first, exactly as ADR 0025 drops them at build time.
    """
    import csv as _csv
    import io

    from opengwasdb.model import analyses as opengwasdb_analyses

    reader = _csv.DictReader(io.StringIO(analyses_tsv), delimiter="\t")
    table = opengwasdb_analyses.AnalysesTable(
        fieldnames=tuple(reader.fieldnames or ()),
        rows=tuple(dict(row) for row in reader),
    )
    active = opengwasdb_analyses.AnalysesTable(
        fieldnames=table.fieldnames,
        rows=tuple(
            row for row in table.rows if row.get("exclude_from_build") != "true"
        ),
    )
    return list(opengwasdb_analyses.validate_analyses(active))


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_text(data: bytes) -> str:
    """SHA-256 hex digest of raw bytes (used for the generator's own identity)."""
    return hashlib.sha256(data).hexdigest()


def _render_tsv(columns: Sequence[str], rows: Iterable[Mapping[str, str]]) -> str:
    lines = ["\t".join(columns)]
    for row in rows:
        values = []
        for name in columns:
            value = row.get(name, "")
            if "\t" in value or "\n" in value or "\r" in value:
                raise CandidateError(
                    f"field {name!r} contains a tab or newline and cannot be one TSV "
                    f"field: {value!r}"
                )
            values.append(value)
        lines.append("\t".join(values))
    return "\n".join(lines) + "\n"


def _float_or_empty(value: Any) -> str:
    if value is None:
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number != number or number in (float("inf"), float("-inf")):  # NaN / inf
        return ""
    return format_sidecar_float(number)


def _int_or_empty(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return ""


__all__ = [
    "DECISION_TABLES",
    "DECISIONS_RECORDED_KEY",
    "OUTSIDE_ROW_DECISIONS",
    "ROW_DECISION_TABLES",
    "RowDecisionTable",
    "ACQUISITION_EVIDENCE_SIDECARS",
    "ANALYSIS_TARGETS_COLUMNS",
    "besd_source_snapshot",
    "acquisition_evidence",
    "bundle_source_repairs",
    "source_lifts",
    "ANCESTRY_SIDECAR_COLUMNS",
    "ANALYSES_COLUMNS",
    "OPTIONAL_ANALYSES_COLUMNS",
    "analyses_columns",
    "CANDIDATE_STATUS",
    "EFFECT_PLACEHOLDER_EXCLUSION_COLUMNS",
    "MAF_FILTER_EXEMPTION_COLUMNS",
    "REFERENCE_OVERLAP_COLUMNS",
    "USABLE_INFO_SCORE_STATES",
    "USABLE_MAF_STATES",
    "CandidateConfiguration",
    "CandidateError",
    "AnalysisMetadata",
    "CandidateTables",
    "EXCLUSION_COLUMNS",
    "HISTORICAL_RECEIPT_SCHEMA_VERSIONS",
    "POLICY_EXCLUSION_CATEGORIES",
    "RECEIPT_FILENAME",
    "RECEIPT_KEYS",
    "RECEIPT_SCHEMA_VERSION",
    "recorded_config_path",
    "RESOLVER_MANIFEST_COLUMNS",
    "SD_ESTIMATION_SIDECAR_COLUMNS",
    "SOURCE_READINESS_COLUMNS",
    "SOURCE_TRUSTED_NO_AF",
    "SUPERPOPULATIONS",
    "SUPPORTED_RECORD_SCHEMA_VERSION",
    "AnalysisOutcome",
    "ResolverRow",
    "ResolverRun",
    "account_kept_records",
    "account_records",
    "parse_receipt_records",
    "analysis_maf_threshold",
    "apply_release_policy",
    "build_candidate_tables",
    "build_resolution_receipt",
    "collection_analysis_ids",
    "compute_resolution_contract",
    "controlled_exclusion_categories",
    "declared_setting_checksums",
    "derive_resolver_manifest",
    "info_score_emission",
    "load_candidate_configuration",
    "maf_threshold_emission",
    "now_utc",
    "read_analysis_metadata",
    "trait_sources",
    "map_candidate_trait_ontologies",
    "read_effect_placeholder_exclusions",
    "read_sample_size_column_exclusions",
    "read_not_imputed_declaration",
    "increment_analyses_columns",
    "increment_not_imputed_sidecar",
    "render_not_imputed_sidecar",
    "read_maf_filter_exempt_analyses",
    "read_resolution_receipt",
    "recompute_fingerprint_digest",
    "reviewed_decisions",
    "scale_verdict_refusal",
    "scale_verdict_required",
    "render_build_yaml",
    "render_column_maps",
    "render_release_yaml",
    "render_resolver_manifest",
    "render_validation_yaml",
    "resolver_argv",
    "resolver_settings",
    "resolver_settings_digest",
    "run_resolver",
    "sha256_file",
    "sha256_text",
    "validate_candidate_analyses",
    "verify_liftover_chain",
    "verify_records",
    "write_resolution_receipt",
]
