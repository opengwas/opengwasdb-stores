#!/usr/bin/env python3
"""The Manifest Generation entry point: one release config -> one candidate Release Bundle.

One command runs the whole shared pipeline (ADR 0036, #287) for any release
config (``docs/spec/release-config.md``), and never invokes Store Release Build
or builds a Store:

    pixi run generate-candidate OGS-00011 \\
      --config resources/generators/gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml \\
      --cores 64

Stages, in order (``--stage``, default ``all``):

    freeze      freeze the Source Inventory from the Source Collection's connector
                files for the Selection (#283), or prove the frozen one is this
                release's; a frozen inventory is never overwritten
    preflight   prove the frozen inventory before any association row is read (#151)
    prepare     derive the canonical resolver manifest from the frozen exact paths,
                and refuse a phenotype label nobody has looked for an ontology term
                for (`pixi run -e curation map-traits`, run after the freeze)
    resolve     invoke `opengwasdb resolve-analyses` (owns the pool and checkpoints)
                into the Source Collection's Resolution Area, reusing every record
                whose fingerprint still matches; keep the records, write the receipt
    verify      account every record the receipt names; fail on missing/stale/edited
    render      Trait Ontology Mapping (#286), then the release policy -- Quality
                Checks (#285), the Assigned Ancestry check and the Store
                Composition Rule -- then render the bundle into the Work Root
    emit        check the rendered bundle and emit it (manifest_generation.emit)

**Increment mode** (``--increment --selection <roster> --reason <text>``, ADR
0045 §3). The release config must be the bundle's own (the ``--config`` its
recorded command names, with the resolver settings its receipt records), and
the frozen Source Inventory may be a new snapshot. Exactly the roster's
Analyses are resolved and rendered: each must be a ready inventory row the
bundle and its increments have never held. Every other row is left as it is.
``emit`` writes them as ``stores/<id>/increments/<nnnn>/``, a candidate
Increment Bundle reconciled to the roster (every listed id admitted or refused
at resolution, nothing else), and touches no other bundle file. Its work files
go under ``<work-root>/<store-id>/increment/``, so the bundle's own receipt
stays as it was.

**A shared Hybrid's Increment** (``--increment --collection-config <config>``,
ADR 0046 §1 and §2) may take Analyses from several Source Collections. The
bundle's own release config and each ``--collection-config`` declare
``shared_hybrid: true``; each other config names its own Source Collection,
frozen inventory, Column Map, defaults and reviewed per-Analysis tables, and
must share every other setting with the bundle's (``shared_policy``): a
difference is refused, naming the setting. Every collection the Increment takes
rows from records its redistribution terms, and only ``permitted`` enters a
public Store (§6). The roster is one list; each id is taken from the one frozen
inventory that holds it, and an id two inventories hold is refused. Each
collection is frozen, preflighted, resolved into its own Resolution Area and
rendered under its own config, in ``<work-root>/<store-id>/increment/sources/
<source-collection-id>/``; their rows are emitted as one Increment Bundle whose
``source_snapshot.sources`` lists each collection with its snapshot, receipt,
digests and terms, and whose ``sidecars/source_collections.tsv`` names each
row's.

``all`` runs every stage. A later stage run on its own repeats the in-memory
steps it needs (``prepare``, ``verify``, ``render``) deterministically, and
never ``freeze``, ``preflight`` or ``resolve``.

Where the files go (#284):

    <inventory.directory>/<snapshot-id>.*   the frozen Source Inventory and its connectors
    <work-root>/<store-id>/                 this Store Release's Work Root
      freeze/<snapshot-id>.json             what the freeze stage found or wrote
      preflight/<snapshot-id>.json
      resolver/analyses.tsv                 this Selection's resolver manifest
      resolver/resolve.log
      resolver/index.json                   the resolver's index for this run
      resolver/resolution_receipt.json      names the records the bundle is decided from
      bundle/                               the rendered candidate, before emit
    <resolution-root>/<source-collection-id>/   the Resolution Area, shared by every Selection
      .lock                                 held by the resolving run and its resolver
      checkpoint/<settings-digest>/         the resolver's records directory, per settings
      records/<analysis>/<digest>/<sha256>.json   kept Resolution Records, write-once

**Resume.** Re-running a stopped run repeats nothing costly: freeze finds the
frozen inventory, and resolution reuses each record whose fingerprint still
matches; there is no `--resume` to pass. The resolution root is deployment
configuration: `--resolution-root`, else OPENGWASDB_RESOLUTION_ROOT, else
ogstores.yaml's `resolution_root`, else /data/opengwasdb/work/resolution.

The registry owns membership, method tiers, thresholds and exclusions;
``opengwasdb`` owns the statistics.

Usage:
    pixi run generate-candidate OGS-00011 --config <release config> --cores 64
    pixi run generate-candidate OGS-00011 --config <release config> --stage render
    python3 -m manifest_generation.generate_candidate OGS-00011 --config <release config> ...
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shlex
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Mapping, Sequence

from manifest_generation import increment_drops
from manifest_generation import resolution_agreement as agreement
from manifest_generation import REPO_ROOT
from manifest_generation.candidate_workflow import (
    DEFAULT_RESOLVER_BIN,
    RECEIPT_FILENAME,
    CandidateConfiguration,
    CandidateError,
    CandidateTables,
    account_records,
    acquisition_evidence,
    bundle_source_repairs,
    apply_release_policy,
    build_candidate_tables,
    build_resolution_receipt,
    derive_resolver_manifest,
    require_licences,
    load_candidate_configuration,
    AnalysisMetadata,
    map_candidate_trait_ontologies,
    trait_sources,
    now_utc,
    read_analysis_metadata,
    read_resolution_receipt,
    render_build_yaml,
    increment_not_imputed_sidecar,
    render_not_imputed_sidecar,
    render_column_maps,
    render_release_yaml,
    render_resolver_manifest,
    render_validation_yaml,
    resolver_argv,
    resolver_executable,
    parent_policy_differences,
    receipt_build,
    receipt_settings_difference,
    resolver_variant_reference,
    release_checkpoint_digest,
    require_build_agreement,
    resolver_tool_identity,
    collection_policy_digest,
    shared_policy_differences,
    shared_hybrid_declaration,
    shared_policy_digest,
    run_resolver,
    sha256_file,
    sha256_text,
    validate_candidate_analyses,
    verify_liftover_chain,
    verify_records,
    write_resolution_receipt,
)
from manifest_generation.completion import blocked_reason
from manifest_generation.emit import (
    add_erratum_text_options,
    read_erratum_text,
    CandidateBundle,
    EmitError,
    IncrementCandidate,
    emit,
    emit_increment,
    read_declarations,
    read_selection,
    render_yaml,
    selection_fields,
)
from manifest_generation.inventory import freeze_release
from manifest_generation.resolution_area import (
    DEFAULT_RESOLUTION_ROOT,
    RESOLUTION_ROOT_ENV_VAR,
    ResolutionArea,
    ResolutionAreaError,
    resolution_root,
)
from manifest_generation.safe_write import atomic_write_bytes
from manifest_generation.trait_ontology_mapping import (
    CanonicalTraitMappingTable,
    TraitOntologyMappingError,
    load_canonical_trait_mapping_table,
    unassessed_labels,
)
from manifest_generation.source_inventory import (
    InventoryError,
    PreflightConfigError,
    preflight,
    read_inventory,
    render_preflight_summary,
)
from ogstores import bundle as bundle_module
from ogstores import engine
from ogstores import increment as increment_module
from ogstores import record_files
from ogstores.increment import FIRST_USE_ROW_COLUMNS
from ogstores.paths import require_valid_store_id

#: The module this entry point runs as, recorded in the bundle's command log.
#: `__spec__.name`, not `__name__`, which is "__main__" under `python3 -m`.
MODULE = __spec__.name
#: The stages, in pipeline order; ``all`` runs every one.
STAGES = ("freeze", "preflight", "prepare", "resolve", "verify", "render", "emit")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("store_id", help="Candidate Store Release id, e.g. OGS-00011")
    parser.add_argument("--config", required=True, help="the release config")
    parser.add_argument("--cores", type=int, help="worker count (default: config runtime.cores)")
    # Refused, not ignored: an operator who passes it expects it to mean something.
    parser.add_argument("--resume", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--stage", choices=STAGES + ("all",), default="all")
    # Verification-only (docs/spec/store-release-workflow.md): run another
    # resolver executable, such as the one a past run's records were resolved
    # with (the OGS-00011 regeneration, #287). The receipt records it, and emit
    # refuses such a receipt into the repository's own registry.
    parser.add_argument("--resolver", default=DEFAULT_RESOLVER_BIN, help=argparse.SUPPRESS)
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    parser.add_argument("--registry-root", help="registry stores/ directory (default: <repo>/stores)")
    parser.add_argument("--artifact-root",
                        help="with --increment: the Artifact Root whose Store the bundle must describe "
                             "(default: OPENGWASDB_ARTIFACT_ROOT, else ogstores.yaml)")
    parser.add_argument("--work-root", help="run manifest/logs/receipt root (default: config output.work_root)")
    parser.add_argument(
        "--resolution-root",
        help="root of the per-Source-Collection Resolution Areas (default: "
        f"{RESOLUTION_ROOT_ENV_VAR}, else ogstores.yaml resolution_root, else "
        f"{DEFAULT_RESOLUTION_ROOT})",
    )
    parser.add_argument(
        "--increment", action="store_true",
        help="emit an Increment Bundle of the unseen Analyses into the validated bundle (ADR 0045)",
    )
    parser.add_argument("--reason", help="with --increment: why the increment is made")
    parser.add_argument("--selection", help="with --increment: the roster file of exactly the Analyses to add")
    parser.add_argument(
        "--require-added", action="append", default=[],
        help="with --increment: an id the increment must admit (repeat for each)",
    )
    parser.add_argument(
        "--replacements",
        help="with --increment: a table of admitted Analyses to rebuild from a repaired source "
        "(analysis_id, fault, issue, repaired[, filter_evidence, maf_threshold, info_score_threshold]; "
        "ADR 0046 §11); each is also in --selection. A floor column moves a reviewed floor upwards",
    )
    parser.add_argument(
        "--readmissions",
        help="with --increment: a table of excluded audit rows to admit (analysis_id, changed, evidence; "
        "ADR 0046 §8); each is also in --selection",
    )
    parser.add_argument(
        "--collection-config", action="append", default=[],
        help="with --increment, for a shared Hybrid: the release config of another Source Collection the "
        "increment takes Analyses from (repeat for each; ADR 0046 §2)",
    )
    parser.add_argument(
        "--print-shared-declaration", action="store_true",
        help="print release.yaml's shared_hybrid block for this config (its ancestry, and the digest of the "
        "shared policy it pins), for the owner declaring an existing Store shared (ADR 0046 §1, §2), and stop",
    )
    parser.add_argument(
        "--drops",
        help="with --increment: a table (analysis_id, reason) of the owner's reviewed exclusions of published "
        "rows to drop, each agreeing with release_policy.reviewed_exclusions; without it every one is dropped (#647)",
    )
    parser.add_argument("--erratum-issue", help="with --increment: the issue the Release Erratum cites")
    add_erratum_text_options(parser, "with --increment: the Release Erratum's text")
    parser.add_argument("--created-at", help=argparse.SUPPRESS)
    parser.add_argument("--frozen-at", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    read_erratum_text(parser, args)
    if args.resolver != DEFAULT_RESOLVER_BIN:
        # Resolved once, here, against the caller's working directory: the
        # resolve stage runs it from the repository root, and the receipt
        # records it, so both must be this one absolute path.
        found = shutil.which(args.resolver) if os.sep not in args.resolver else args.resolver
        if found is None or not Path(found).is_file():
            parser.error(f"--resolver {args.resolver!r} is not an executable file")
        args.resolver = str(Path(found).resolve())
    if args.increment and not (args.reason and args.selection):
        parser.error("--increment needs --reason and --selection")
    if not args.increment and (args.replacements or args.readmissions or args.drops
                               or args.erratum_issue or args.erratum_text):
        parser.error("--replacements, --readmissions, --drops and --erratum-* apply only with --increment")
    if not args.increment and args.collection_config:
        parser.error("--collection-config applies only with --increment: a shared Hybrid's Increment (ADR 0046 §2)")
    if args.resume:
        parser.error(
            "--resume is no longer an option: reuse is automatic (#284). Every run reuses "
            "each Resolution Record whose fingerprint still matches; drop the flag"
        )
    return args


class Pipeline:
    """Shared state for one candidate run across the stages."""

    def __init__(
        self, args: argparse.Namespace, repo_root: Path, operator_command: str,
        *, config_path: Path | None = None, sources_root: Path | None = None,
    ) -> None:
        self.args = args
        self.repo_root = repo_root
        self.store_id = require_valid_store_id(args.store_id)
        #: Another Source Collection's release config, for one source of a shared Hybrid's
        #: Increment (ADR 0046 §2); ``None`` for the ``--config`` itself.
        self._config_file = config_path
        self.config: CandidateConfiguration = load_candidate_configuration(
            self._config_path(), repo_root
        )
        self.registry_root = (
            Path(args.registry_root) if args.registry_root else repo_root / "stores"
        )
        self.work_root = Path(args.work_root) if args.work_root else self.config.base.work_root
        self.run_root = self.work_root / self.store_id
        if sources_root is not None:
            # One source of a shared Hybrid's Increment: its own work files (ADR 0046 §2).
            self.run_root = sources_root / self.config.base.source_collection_id
        elif args.increment:
            # An increment's run keeps its own receipt and reports, beside the bundle's (ADR 0045 §3).
            self.run_root = self.run_root / "increment"
        resolver_root = self.run_root / "resolver"
        self.resolver_manifest_path = resolver_root / "analyses.tsv"
        self.resolver_log_path = resolver_root / "resolve.log"
        self.index_path = resolver_root / "index.json"
        self.receipt_path = resolver_root / RECEIPT_FILENAME
        self.rendered_path = self.run_root / "bundle"
        # Records are kept per Source Collection, not per Store Release (#284).
        self.resolution_area = ResolutionArea.for_collection(
            resolution_root(args.resolution_root, repo_root=repo_root),
            self.config.base.source_collection_id,
        )
        snapshot_id = self.config.base.inventory_snapshot_id
        self.freeze_report_path = self.run_root / "freeze" / f"{snapshot_id}.json"
        self.preflight_report_path = self.run_root / "preflight" / f"{snapshot_id}.json"
        self.cores = args.cores if args.cores is not None else self.config.base.cores
        # The executed command log starts with the operator invocation; the
        # resolver argv is appended when it actually runs.
        self.commands: list[str] = [operator_command]

        #: The reviewed comparison that lets this run's resolver build differ from its bundle's, if any.
        self.build_review: dict[str, Any] | None = None
        #: An Increment's drops (``declared_drops``), set as its run starts, and the sidecar recording them.
        self.drops: tuple[dict, ...] = ()
        self.drop_sidecars: dict[str, str] = {}
        self.recorded_build: tuple[str, str | None] | None = None
        #: Whether the Increment resolves against another variant list than the bundle did, as a review allows.
        self.variant_lists: tuple[str | None, str | None] | None = None

    def _config_path(self) -> Path:
        path = self._config_file if self._config_file is not None else Path(self.args.config)
        return path if path.is_absolute() else self.repo_root / path

    def source(self, config_path: Path | str) -> "Pipeline":
        """One Source Collection of a shared Hybrid's Increment, under its own release config.

        It keeps its own work files, in ``<increment>/sources/<source-collection-id>/``, and
        resolves into its own collection's Resolution Area (ADR 0046 §2).
        """
        source = Pipeline(self.args, self.repo_root, self.commands[0], config_path=Path(config_path),
                          sources_root=self.run_root / "sources")
        source.work_root = self.work_root
        return source

    @property
    def inventory_path(self) -> Path:
        return self.config.base.inventory_path

    @property
    def provenance_path(self) -> Path:
        return self.config.base.inventory_provenance_path


def stage_freeze(pipeline: Pipeline) -> dict:
    outcome = freeze_release(pipeline.config.base, frozen_at=pipeline.args.frozen_at)
    report = {"snapshot_id": pipeline.config.base.inventory_snapshot_id, **outcome.as_dict()}
    pipeline.freeze_report_path.parent.mkdir(parents=True, exist_ok=True)
    pipeline.freeze_report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    verb = "Froze" if outcome.frozen else "Found the frozen"
    print(
        f"{verb} Source Inventory {pipeline.config.base.inventory_snapshot_id} "
        f"({outcome.provenance_path}) for Selection {pipeline.config.base.selection.as_dict()}"
    )
    return report


def stage_preflight(pipeline: Pipeline) -> dict:
    inventory_path = pipeline.inventory_path
    if not record_files.stored(inventory_path).is_file():
        raise InventoryError(
            f"frozen source inventory not found: {inventory_path}; run the freeze stage first"
        )
    rows = read_inventory(inventory_path)
    result = preflight(
        inventory_path=inventory_path,
        provenance_path=pipeline.provenance_path,
        rows=rows,
        config=replace(pipeline.config.base, work_root=pipeline.work_root),
        repo_root=pipeline.repo_root,
        cores=pipeline.cores,
    )
    report_path = pipeline.preflight_report_path
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(result.report, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    print(render_preflight_summary(result.report))
    print(f"Report: {report_path}")
    if not result.ok:
        raise CandidateError(
            "preflight failed: "
            + "; ".join(result.failures)
            + f". See {report_path}"
        )
    return result.report


def ensure_preflight(pipeline: Pipeline) -> None:
    """Run the preflight first when a later stage is asked for and its report is missing (review round 2).

    Render records the report the preflight writes, so a staged run (`--stage resolve`, then
    `--stage render`) that skipped it would fail after resolution. It is the same check the
    full run makes, run once, before anything is resolved.
    """
    if not pipeline.preflight_report_path.is_file():
        print(f"No preflight report at {pipeline.preflight_report_path}: running the preflight stage first")
        stage_preflight(pipeline)


def registered_analysis_ids(b: bundle_module.Bundle) -> set[str]:
    """Every id the bundle already holds, admitted or not, and every id an increment declares.

    An increment may add only Analyses outside this set (ADR 0045 §3). A
    withdrawn increment's ids are free again.
    """
    admitted, excluded = bundle_module.membership_ids(b)
    ids = {*admitted, *excluded}
    try:
        increments = increment_module.load(b)
    except increment_module.IncrementError as exc:
        raise CandidateError(str(exc)) from exc
    for inc in increments:
        if inc.status != "withdrawn":
            ids |= {row.get("analysis_id", "") for row in inc.rows()[1]}
    return ids


def _admitted(store_id: str, registry_root: Path) -> tuple[list[tuple[Mapping[str, Any], set[str]]], set[str]]:
    """Each standing source snapshot with the Analyses it admitted, and the folded Store's admitted ids."""
    if not (registry_root / store_id / "release.yaml").is_file():
        return [], set()
    b = bundle_module.load(store_id, registry_root=registry_root)
    snapshots = [(b.release.get("source_snapshot") or {}, set(bundle_module.membership_ids(b)[0]))]
    admitted = set(snapshots[0][1])
    try:
        increments = increment_module.load(b)
    except increment_module.IncrementError as exc:
        raise CandidateError(str(exc)) from exc
    for inc in increments:
        if inc.status == "withdrawn":
            continue
        admitted -= set(inc.drop_ids)
        added = {row["analysis_id"] for row in inc.rows()[1] if row.get("exclude_from_build") != "true"}
        admitted = (admitted - {row["analysis_id"] for row in inc.rows()[1]}) | added
        snapshots.append((inc.document.get("source_snapshot") or {}, added))
    return snapshots, admitted


def admitted_ids(store_id: str, registry_root: Path) -> set[str]:
    """The Analyses the registered Store admits, its standing Increments folded in; empty for a new Store."""
    return _admitted(store_id, registry_root)[1]


def admitted_fingerprints(
    store_id: str, registry_root: Path, *, resolution_root: Path | None = None
) -> dict[str, str]:
    """``analysis_id -> fingerprint_digest`` of the Resolution Record each published Analysis was admitted on.

    Read from the Resolution Receipts the release and each standing Increment name
    (``source_snapshot.resolver_receipt``, or each of its ``sources``), each by its recorded
    sha256 through the one lookup emit and ``bundle-check`` use (``resolution_agreement``), so a
    copy kept by content stands in once the Work Root's is gone; and only for the Analyses the
    folded Store admits. Empty for a Store not yet registered. A record without the Top Hits
    counts stands only where it is this one (#643).
    """
    snapshots, admitted = _admitted(store_id, registry_root)
    areas = agreement.resolution_areas(resolution_root)
    fingerprints: dict[str, str] = {}
    for snapshot, ids in snapshots:
        listed = snapshot.get("sources") if isinstance(snapshot.get("sources"), list) else [snapshot]
        for entry in (e for e in listed if isinstance(e, Mapping)):
            path, sha256 = entry.get("resolver_receipt"), entry.get("resolver_receipt_sha256")
            if not path:
                continue
            if sha256:
                try:
                    records = agreement.read_receipt(path, sha256, areas=areas).get("records") or {}
                except agreement.AgreementError:
                    continue
            elif Path(path).is_file():
                records = read_resolution_receipt(Path(path)).get("records") or {}
            else:
                continue
            for analysis_id in ids & admitted:
                found = records.get(analysis_id)
                if isinstance(found, dict) and found.get("fingerprint_digest"):
                    fingerprints[analysis_id] = str(found["fingerprint_digest"])
    return fingerprints


#: The Release Statuses whose rows a Store has published: built, and so in a Store, and not retired.
PUBLISHED_RELEASE_STATUSES: frozenset[str] = frozenset({"built", "validated"})


def published_sources(store_id: str, registry_root: Path) -> dict[str, tuple[str, str]]:
    """``analysis_id -> (checksum, stored_effect_scale)`` of each row the Store publishes.

    The release's rows, admitted or excluded, folded with each published Increment's (a later row
    replaces an earlier one; a drop removes it). Keyed by ``analysis_id`` and by
    ``source_analysis_id``, so a shared Hybrid's source-keyed rows find theirs. Empty for a Store
    not yet registered or not built: a Candidate Bundle, or an accepted one not yet built, has
    published nothing, and neither has an open Increment, so neither can exempt its own rows
    (#643 F2 review). An Analysis still on the file and scale of its published row needs no new
    scale verdict (ADR 0046 §9): a rebuild from source decides it as before, and a re-admission
    carries new bytes. Only the rows the Store holds count: an excluded audit row was never
    admitted, so a re-admission of it on the same bytes is judged like a new Analysis by every
    gate that takes this exemption (#647 review).
    """
    if not (registry_root / store_id / "release.yaml").is_file():
        return {}
    b = bundle_module.load(store_id, registry_root=registry_root)
    if b.status not in PUBLISHED_RELEASE_STATUSES:
        return {}
    with record_files.open_text(b.analyses_path) as handle:
        rows: dict[str, dict[str, str]] = {
            row["analysis_id"]: row for row in csv.DictReader(handle, delimiter="\t")
        }
    try:
        increments = increment_module.load(b)
    except increment_module.IncrementError as exc:
        raise CandidateError(str(exc)) from exc
    for inc in increments:
        if inc.status != "published":
            continue
        for analysis_id in inc.drop_ids:
            rows.pop(analysis_id, None)
        rows.update({row["analysis_id"]: row for row in inc.rows()[1]})
    found: dict[str, tuple[str, str]] = {}
    for row in rows.values():
        if row.get("exclude_from_build") == "true":
            continue
        entry = (row.get("checksum", ""), row.get("stored_effect_scale", ""))
        found[row["analysis_id"]] = entry
        if row.get("source_analysis_id"):
            found.setdefault(row["source_analysis_id"], entry)
    return found


def _recorded_config(b: bundle_module.Bundle) -> str | None:
    """The `--config` of the generate-candidate command the bundle's release.yaml records."""
    commands = (b.release.get("generator") or {}).get("commands") or []
    for command in commands:
        tokens = shlex.split(str(command))
        if MODULE not in tokens:
            continue
        for index, token in enumerate(tokens):
            if token == "--config" and index + 1 < len(tokens):
                return tokens[index + 1]
            if token.startswith("--config="):
                return token.split("=", 1)[1]
    return None


def require_bundle_describes_store(pipeline: Pipeline, b: bundle_module.Bundle) -> None:
    """The Store at the Artifact Root is the release the bundle's Validation Record names (#647 review 2).

    A `publish-correction` gives the Store a new release and writes the corrected bundle in the
    checkout it ran from; a checkout from before it renders against the old rows. Read from the
    Store's own `manifest.json`, without the engine; a host with no Store there is not compared.
    """
    from ogstores import paths as paths_module

    root = Path(pipeline.args.artifact_root) if pipeline.args.artifact_root else paths_module.artifact_root(
        repo_root=pipeline.repo_root)
    manifest = paths_module.store_path(pipeline.store_id, root) / "manifest.json"
    try:
        store_release = json.loads(manifest.read_text(encoding="utf-8")).get("release_id")
    except FileNotFoundError:
        return
    except (OSError, ValueError, AttributeError) as exc:
        raise CandidateError(f"{pipeline.store_id}: the Store's {manifest} cannot be read: {exc}") from exc
    described = (b.validation.get("observed") or {}).get("release_id") if isinstance(b.validation, dict) else None
    if store_release != described:
        raise CandidateError(
            f"{pipeline.store_id}: the Store at {manifest.parent} is release {store_release!r}, and this checkout's "
            f"bundle describes {described!r}. After a publish-correction the checkout must hold the corrected "
            "bundle: check out the revision the correction committed, or name the Artifact Root it was published "
            "into. Nothing was rendered.")


def require_bundle_release_config(pipeline: Pipeline) -> None:
    """An increment runs under its bundle's own release config and resolver settings (ADR 0045 §3)."""
    b = bundle_module.load(pipeline.store_id, registry_root=pipeline.registry_root)
    ineligible = increment_module.eligibility_errors(b)
    if ineligible:
        raise CandidateError(f"{pipeline.store_id}: " + "; ".join(ineligible))
    recorded = _recorded_config(b)
    if recorded is None:
        raise CandidateError(
            f"{pipeline.store_id}: release.yaml records no generate-candidate --config, so the bundle's own "
            "release config cannot be confirmed"
        )
    recorded_path = Path(recorded) if Path(recorded).is_absolute() else pipeline.repo_root / recorded
    if recorded_path.resolve() != pipeline._config_path().resolve():
        raise CandidateError(
            f"{pipeline.store_id}: --config {pipeline.args.config} is not the bundle's own release config, "
            f"{recorded}; an increment runs under the config its bundle was emitted with"
        )
    require_bundle_describes_store(pipeline, b)
    bundle_receipt = destination_receipt(pipeline, b)
    if not bundle_module.shared_hybrid_ancestry(b) and not pipeline.args.collection_config:
        # One Source Collection: the bundle's, by identity, not by the config's path (review round 2).
        own = agreement.receipt_collection(bundle_receipt)
        if own != pipeline.config.base.source_collection_id:
            raise CandidateError(
                f"{pipeline.store_id}: the release config reads Source Collection "
                f"{pipeline.config.base.source_collection_id!r}, and the bundle's rows were resolved for {own!r}; "
                "a Store that is not a shared Hybrid takes rows only from its own collection (ADR 0046 §1)"
            )
    try:
        current = resolver_tool_identity(pipeline.config)
        if receipt_build(bundle_receipt) != current:
            pipeline.variant_lists = agreement.variant_lists(bundle_receipt, resolver_variant_reference(pipeline.config))
        if pipeline.variant_lists:
            bundle_receipt = agreement.under_reviewed_reference(bundle_receipt, current, pipeline.variant_lists)
    except agreement.AgreementError as exc:
        raise CandidateError(f"{pipeline.store_id}: the bundle's resolver receipt {exc}") from exc
    difference = receipt_settings_difference(bundle_receipt, pipeline.config)
    if difference is not None:
        raise CandidateError(
            f"{pipeline.store_id}: {difference.replace('it was resolved under', 'the bundle was resolved under')}; "
            "a new setting is a new Store id (ADR 0045 §1)"
        )
    # The admission policy is the bundle's, as its receipt and rows record it (review blocker 1).
    pinned = parent_policy_differences(bundle_receipt, b.root / "analyses.tsv", pipeline.config)
    if pinned:
        raise CandidateError(
            f"{pipeline.store_id}: the release config admits Analyses otherwise than its bundle did (ADR 0045 §1, "
            "ADR 0046 §2):\n  - " + "\n  - ".join(pinned)
        )
    if bundle_module.shared_hybrid_ancestry(b):
        # The whole shared policy, every admission rule the generator has, as the Store pins it: in its
        # receipt, or in its declaration when it was declared shared afterwards (review round 2).
        pinned_digest = agreement.pinned_policy_digest(b.release, bundle_receipt)
        own_digest = shared_policy_digest(pipeline.config)
        if pinned_digest != own_digest:
            raise CandidateError(
                f"{pipeline.store_id}: the release config's shared policy has digest {own_digest}, and the Store "
                f"pins {pinned_digest or 'none'} (release.yaml shared_hybrid.policy_digest or its receipt); every "
                "Source Collection's rows meet the policy the Store was declared shared under (ADR 0046 §2). "
                "`generate-candidate --print-shared-declaration` prints this config's"
            )
    # The settings match exactly; the build may move only under a reviewed comparison
    # naming both builds (ADR 0045 §1, owner 27 Dec 2026).
    recorded_build = pipeline.recorded_build = receipt_build(bundle_receipt)
    if recorded_build is not None:
        pipeline.build_review = require_build_agreement(
            recorded_build, current, what=f"{pipeline.store_id}'s bundle", lists=pipeline.variant_lists
        )


def destination_receipt(pipeline: Pipeline, b: bundle_module.Bundle) -> dict[str, Any]:
    """The receipt the bundle's rows were resolved under, by its recorded bytes; a copy is kept by content.

    The recorded path is a Work Root file a later ``--stage resolve`` rewrites, so it stands only
    while it holds the recorded sha256; otherwise its kept copy does (review round 2). Once read, a
    copy is kept in the collection's Resolution Area, where no later run writes over it.
    """
    snapshot = b.release.get("source_snapshot") if isinstance(b.release.get("source_snapshot"), Mapping) else {}
    if not snapshot.get("resolver_receipt"):
        raise CandidateError(f"{pipeline.store_id}: release.yaml records no resolver receipt to compare settings with")
    areas = agreement.resolution_areas(pipeline.resolution_area.root.parent)
    try:
        found, receipt = agreement.locate_receipt(
            snapshot["resolver_receipt"], snapshot.get("resolver_receipt_sha256"), areas=areas)
    except agreement.AgreementError as exc:
        raise CandidateError(f"{pipeline.store_id}: the bundle's resolver receipt: {exc}") from exc
    if agreement.receipt_collection(receipt) == pipeline.resolution_area.root.name:
        pipeline.resolution_area.keep_evidence(found)
    return receipt


def declared_resolver(pipeline: Pipeline, resolver_block: Mapping[str, Any]) -> dict[str, Any]:
    """An Increment's ``resolver``: the receipt's settings, their formula, its build, and any reviewed move."""
    declared = {
        "argv": resolver_block.get("argv"),
        "settings_digest": resolver_block["settings_digest"],
        "opengwasdb_version": resolver_block["opengwasdb_version"],
        "opengwasdb_git_hash": resolver_block.get("opengwasdb_git_hash"),
    }
    if "settings_formula" in resolver_block:
        declared["settings_formula"] = resolver_block["settings_formula"]
    if pipeline.build_review:
        declared["build_review"] = pipeline.build_review
    return declared


def increment_selection(pipeline: Pipeline, rows: list, manifest: list, listed: Sequence[str] | None = None) -> list:
    """Exactly the roster's resolver rows (ADR 0045 §3, #546 ruling 5); refuses an unknown, unready or held id.

    ``listed`` is one Source Collection's share of a shared Hybrid's roster (ADR 0046 §2),
    whose declarations :func:`split_roster` has reconciled with the whole roster already.
    """
    whole = listed is None
    listed = read_selection(pipeline.args.selection) if whole else tuple(listed)
    inventory = {row.analysis_id: row for row in rows}
    seen = registered_analysis_ids(bundle_module.load(pipeline.store_id, registry_root=pipeline.registry_root))
    # A held id is rendered again only as a declared replacement or re-admission (ADR 0046 §8, §11);
    # the contract judges which rows each may name.
    declared = {
        a for entry in (*increment_declarations(pipeline, "replacements"), *increment_declarations(pipeline, "readmissions"))
        for a in entry["analysis_ids"]
    }
    unknown = [a for a in listed if a not in inventory]
    unready = [a for a in listed if a in inventory and not inventory[a].ready]
    held = [a for a in listed if a in seen and a not in declared]
    off_roster = sorted(declared - set(listed)) if whole else []
    problems = []
    if unknown:
        problems.append(f"not in the frozen Source Inventory: {unknown[:10]}")
    if unready:
        problems.append(f"not ready in it: {unready[:10]}")
    if held:
        problems.append(f"already in the bundle or an increment: {held[:10]}")
    if off_roster:
        problems.append(f"declared but not in the selection: {off_roster[:10]}")
    if problems:
        raise CandidateError(f"{pipeline.store_id}: the selection lists Analyses " + "; ".join(problems))
    wanted = set(listed)
    return [row for row in manifest if row.analysis_id in wanted]


def declared_drops(pipeline: Pipeline) -> tuple[dict, ...]:
    """The Increment's drops: the owner's reviewed exclusions of rows the Store admits (#647).

    Read from the release config and each ``--collection-config``, narrowed by ``--drops``.
    Each is a defect, so drops need ``--erratum-issue`` and ``--erratum-text``. An excluded
    published Analysis left undropped is reported (``increment_drops``).
    """
    configs = [pipeline.config, *(load_candidate_configuration(Path(c), pipeline.repo_root)
                                  for c in pipeline.args.collection_config)]
    try:
        found = increment_drops.reviewed_drops(
            increment_drops.merged_exclusions([c.reviewed_exclusions for c in configs]),
            admitted_ids(pipeline.store_id, pipeline.registry_root),
            Path(pipeline.args.drops) if pipeline.args.drops else None)
    except (increment_drops.DropsError, OSError) as exc:
        raise CandidateError(f"{pipeline.store_id}: {exc}") from exc
    if found.drops and not (pipeline.args.erratum_issue and pipeline.args.erratum_text):
        raise CandidateError(
            f"{pipeline.store_id}: the increment drops {len(found.drops)} published Analyses the owner excluded "
            f"({', '.join(d['analysis_id'] for d in found.drops[:10])}); each is a defect, so give "
            "--erratum-issue and --erratum-text (or --erratum-text-file)")
    increment_drops.write_report(found, pipeline.run_root / increment_drops.REPORT_FILE)
    sources, consulted = {}, []
    for config in configs:
        named = Path(config.base.path)
        relative = named.relative_to(pipeline.repo_root) if named.is_relative_to(pipeline.repo_root) else named
        consulted.append(str(relative))
        for analysis_id in config.reviewed_exclusions:
            sources.setdefault(analysis_id, str(relative))
    exclusions = increment_drops.merged_exclusions([c.reviewed_exclusions for c in configs])
    text = increment_drops.sidecar_text(found, exclusions, sources)
    pipeline.drop_sidecars = {increment_drops.CONFIGS_SIDECAR: increment_drops.configs_text(consulted),
                              **({increment_drops.SIDECAR: text} if text else {})}
    if found.kept:
        print(f"WARNING: {pipeline.store_id}: {len(found.kept)} published Analyses the owner excluded are not "
              f"dropped by this increment: {', '.join(a for a, _ in found.kept)} "
              f"({pipeline.run_root / increment_drops.REPORT_FILE})", file=sys.stderr)
    return found.drops


def increment_declarations(pipeline: Pipeline, key: str) -> tuple[dict, ...]:
    """The `--replacements` or `--readmissions` table as `increment.yaml`'s entries; none when not given."""
    path = getattr(pipeline.args, key, None)
    return read_declarations(path, key) if path else ()


def parent_analyses_columns(pipeline: Pipeline) -> tuple[str, ...]:
    """The header of the parent bundle's ``analyses.tsv``, which an Increment's must equal (ADR 0045 §2, #618)."""
    b = bundle_module.load(pipeline.store_id, registry_root=pipeline.registry_root)
    with record_files.open_text(b.analyses_path) as handle:
        return tuple(handle.readline().rstrip("\r\n").split("\t"))


def trait_mapping_table(pipeline: Pipeline) -> CanonicalTraitMappingTable:
    """The Canonical Trait Mapping Table the release config names."""
    try:
        return load_canonical_trait_mapping_table(pipeline.config.base.canonical_trait_mapping_table)
    except TraitOntologyMappingError as exc:
        raise CandidateError(str(exc)) from exc


def require_assessed_traits(pipeline: Pipeline, metadata: Mapping[str, AnalysisMetadata]) -> None:
    """Refuse a phenotype label with no term that curation never looked for, before anything is resolved."""
    labels = list(unassessed_labels(trait_sources(metadata), trait_mapping_table(pipeline)))
    if labels:
        raise CandidateError(
            f"{len(labels)} trait label(s) have no source ontology term and were never assessed for "
            f"one, e.g. {', '.join(map(repr, labels[:5]))}. Assess them, review and commit the changed "
            "Canonical Trait Mapping Table, then run this again:\n"
            f"    pixi run -e curation map-traits --config {pipeline.config.base.path}"
        )


def stage_prepare(pipeline: Pipeline, listed: Sequence[str] | None = None) -> tuple[list, dict]:
    rows = read_inventory(pipeline.inventory_path)
    ready_ids = [row.analysis_id for row in rows if row.ready]
    metadata = read_analysis_metadata(pipeline.provenance_path, ready_ids)
    published = published_sources(pipeline.store_id, pipeline.registry_root)
    manifest = derive_resolver_manifest(
        rows, pipeline.config, metadata, adds_to_store=bool(pipeline.args.increment), published=published)
    if pipeline.args.increment:
        manifest = increment_selection(pipeline, rows, manifest, listed)
    require_licences(pipeline.config, [row.analysis_id for row in manifest])
    # A rebuild of a published Analysis is not held up: the rule is for what is new to the Store.
    require_assessed_traits(pipeline, {
        row.analysis_id: metadata[row.analysis_id] for row in manifest if row.analysis_id not in published})
    pipeline.resolver_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    pipeline.resolver_manifest_path.write_text(
        render_resolver_manifest(manifest), encoding="utf-8"
    )
    print(
        f"Resolver manifest: {pipeline.resolver_manifest_path} "
        f"({len(manifest)} ready Analyses)"
    )
    return manifest, metadata


def require_locked_engine(resolver_bin: str, config: CandidateConfiguration | None = None) -> None:
    """The pinned resolver must be the engine pixi.lock resolves (#253).

    The same check, in the same words, as the release guard: Manifest
    Generation and Store Release Build cannot run under different engines
    without one of them saying so. A `--resolver` override is for verification
    into a temporary registry, which `refuse_overridden_resolver` keeps out of
    `stores/`, so it is not checked here. A resolver the release config
    declares (#557) must be the commit it declares, not the lock's.
    """
    if config is not None and config.base.resolver is not None and config.base.resolver.executable:
        if resolver_bin == config.base.resolver.executable:
            resolver_tool_identity(config)  # refuses an install recording another commit
            return
    if resolver_bin != DEFAULT_RESOLVER_BIN:
        return
    try:
        expected = engine.locked_commit()
    except engine.EnginePinError as exc:
        raise CandidateError(str(exc)) from exc
    refusal = engine.mismatch(engine.identify(engine.find_executable(resolver_bin)), expected)
    if refusal is not None:
        raise CandidateError(refusal)


def stage_resolve(pipeline: Pipeline, manifest: list) -> None:
    # A --resolver override (verification only) wins; else the release's own (#557).
    resolver_bin = (
        pipeline.args.resolver
        if pipeline.args.resolver != DEFAULT_RESOLVER_BIN
        else resolver_executable(pipeline.config)
    )
    require_locked_engine(resolver_bin, pipeline.config)
    area = pipeline.resolution_area
    # The resolver opens the declared liftover chain, so its bytes are checked
    # before anything else here (#292): composing the settings below reads no
    # host file, and a CI runner has no /data to read.
    verify_liftover_chain(pipeline.config)
    # Each set of resolver settings has its own checkpoint, so a Selection
    # resolved under other settings never evicts this one's records (#284).
    checkpoint_digest = release_checkpoint_digest(pipeline.config)
    checkpoint = area.checkpoint_dir(checkpoint_digest)
    argv = resolver_argv(
        resolver_bin=resolver_bin,
        manifest_path=pipeline.resolver_manifest_path,
        records_dir=checkpoint,
        config=pipeline.config,
        cores=pipeline.cores,
    )
    pipeline.commands.append(" ".join(argv))
    # One run at a time per Source Collection. The resolver holds the lock too,
    # so a killed run cannot let a second one interleave with it.
    with area.exclusive(f"{MODULE} {pipeline.store_id}") as lock_fd:
        print("Running: " + " ".join(argv))
        run = run_resolver(
            argv, cwd=pipeline.repo_root, log_path=pipeline.resolver_log_path, pass_fds=(lock_fd,)
        )
        if run.returncode != 0:
            raise CandidateError(
                f"resolver exited {run.returncode}; see {run.log_path}"
            )
        print(f"Resolver log: {run.log_path}")

        # A successful exit is not enough: account the records, keep them, then
        # bind the receipt to them and the contract they were resolved under. A
        # later standalone verify/emit is only trustworthy against this receipt.
        records, failures = account_records(manifest, checkpoint)
        if failures:
            raise CandidateError(
                f"resolver exited 0 but {len(failures)} record(s) are not accountable; refusing "
                "to bind a receipt:\n  - " + "\n  - ".join(failures)
            )
        index_bytes = (checkpoint / "index.json").read_bytes()
        index = json.loads(index_bytes)
        kept = {row.analysis_id: area.keep(checkpoint, row.analysis_id) for row in manifest}
        atomic_write_bytes(
            pipeline.index_path, index_bytes, pipeline.index_path.parent, overwrite=True
        )
        receipt = build_resolution_receipt(
            manifest_rows=manifest,
            config=pipeline.config,
            manifest_path=pipeline.resolver_manifest_path,
            area=area,
            kept=kept,
            argv=argv,
            checkpoint_digest=checkpoint_digest,
            index=index,
            override=resolver_override(pipeline.args.resolver),
            invocation=pipeline.commands[0],
            repo_root=pipeline.repo_root,
        )
        write_resolution_receipt(pipeline.receipt_path, receipt)
    print(
        f"Resolution receipt: {pipeline.receipt_path} ({len(records)} records kept in "
        f"{area.root})"
    )


def resolver_override(resolver: str) -> dict[str, str] | None:
    """The receipt's record of a ``--resolver`` override: the executable's path and sha256."""
    if resolver == DEFAULT_RESOLVER_BIN:
        return None
    path = Path(resolver)
    if not path.is_absolute() or not path.is_file():
        raise CandidateError(
            f"--resolver {resolver!r} is not an absolute path to an executable file; "
            "parse_args resolves it"
        )
    return {"path": str(path), "sha256": sha256_file(path)}


def refuse_overridden_resolver(receipt: dict, *, registry_root: Path, repo_root: Path) -> None:
    """Refuse a receipt another resolver made from the repository's own registry.

    ``--resolver`` exists for verification runs into a temporary registry; a
    candidate in ``stores/`` is decided by the pinned resolver (ADR 0032). A
    receipt into ``stores/`` must therefore say so: ``resolver.override`` null.
    One without the key, written before #287 or stripped of it, is refused too.
    """
    if Path(registry_root).resolve() != (Path(repo_root) / "stores").resolve():
        return  # A temporary registry: verification may use any resolver.
    resolver = receipt.get("resolver")
    if not isinstance(resolver, dict) or "override" not in resolver:
        # Written before the marker existed, or stripped of it: nothing shows
        # the pinned resolver made it.
        raise CandidateError(
            "the resolution receipt does not record whether --resolver overrode the pinned "
            "opengwasdb (resolver.override), so it may not emit into the repository's "
            f"registry {registry_root}; re-run the resolve stage, which reuses every "
            "matching record and rewrites the receipt"
        )
    override = resolver["override"]
    if override is not None:
        raise CandidateError(
            f"the resolution receipt was made by --resolver {override.get('path')!r}, not the "
            "pinned opengwasdb: it is verification-only and may not emit into the "
            f"repository's registry {registry_root}; emit into a temporary --registry-root"
        )


def stage_verify(pipeline: Pipeline, manifest: list) -> tuple[list, dict]:
    records, failures = verify_records(
        manifest,
        config=pipeline.config,
        manifest_path=pipeline.resolver_manifest_path,
        receipt_path=pipeline.receipt_path,
        index_path=pipeline.index_path,
    )
    if failures:
        raise CandidateError(
            f"{len(failures)} resolver accounting failure(s); refusing to finalise:\n  - "
            + "\n  - ".join(failures)
        )
    index = json.loads(pipeline.index_path.read_text(encoding="utf-8"))
    return records, index


def stage_render(
    pipeline: Pipeline,
    manifest: list,
    metadata: dict,
    records: list,
    index: dict,
) -> tuple[CandidateBundle, CandidateTables]:
    """Trait Ontology Mapping, the release policy and rendering; the bundle lands in the Work Root."""
    tables, trait_ontology_run = render_tables(pipeline, manifest, metadata, records, index)
    return render_candidate(pipeline, manifest, index, tables, trait_ontology_run)


def render_tables(
    pipeline: Pipeline,
    manifest: list,
    metadata: dict,
    records: list,
    index: dict,
) -> tuple[CandidateTables, object]:
    """Trait Ontology Mapping and the release policy: the tables, checked against the Analysis schema."""
    # Trait Ontology Mapping (#286, ADR 0036 step 5): after verification, from
    # the frozen Source Metadata Table's source terms and the Canonical Trait
    # Mapping Table the release config names.
    metadata, trait_ontology_run = map_candidate_trait_ontologies(metadata, trait_mapping_table(pipeline))
    print(
        "Trait Ontology Mapping: "
        + ", ".join(
            f"{method}={count}"
            for method, count in trait_ontology_run.provenance()["method_counts"].items()
        )
    )

    # Release policy (ADR 0036 step 6): Quality Checks, the Assigned Ancestry
    # check and the Store Composition Rule.
    rows = read_inventory(pipeline.inventory_path)
    if pipeline.args.increment:
        # Only the Analyses this increment resolved: every other row stays as it is (ADR 0045 §3).
        selected = {row.analysis_id for row in manifest}
        rows = [row for row in rows if row.analysis_id in selected]
    outcomes = apply_release_policy(rows, pipeline.config, metadata, {
        record["analysis_id"]: record for record in records
    }, manifest_rows=manifest, admitted_on=admitted_fingerprints(
        pipeline.store_id, pipeline.registry_root, resolution_root=pipeline.resolution_area.root.parent),
        published=admitted_ids(pipeline.store_id, pipeline.registry_root))
    tables = build_candidate_tables(
        inventory_rows=rows,
        outcomes=outcomes,
        config=pipeline.config,
        index_summary=index,
        # A region-filtered release carries its filtering's plan and counts (#300),
        # and only from files filtered to its own region policy (#282 review).
        acquisition_evidence=acquisition_evidence(
            pipeline.config.base, [row.analysis_id for row in rows if row.ready]
        ),
        # An Increment's rows join the parent's table, so they take its header,
        # an optional column the parent has blank where they have no value (#618).
        parent_columns=(
            parent_analyses_columns(pipeline) if pipeline.args.increment else None
        ),
    )
    print(
        f"Release policy: {tables.included_rows} included, {tables.excluded_rows} excluded"
        + (
            " (" + ", ".join(f"{k}={v}" for k, v in tables.exclusion_counts.items()) + ")"
            if tables.exclusion_counts
            else ""
        )
    )
    if pipeline.config.completion is not None:
        reason = blocked_reason(pipeline.config.completion.reference)
        print(
            "Reference completion (ADR 0037): "
            + (
                f"{reason}: rendering it observed-only, with no complete block"
                if reason
                else f"{pipeline.config.completion.resource_id} is qualified and active: "
                "this bundle declares both phases under its own id"
            )
        )
    if tables.reference_overlap_errors:
        raise CandidateError("bundle reference-overlap validation failed:\n  - "
                             + "\n  - ".join(tables.reference_overlap_errors))
    schema_errors = validate_candidate_analyses(tables.analyses_tsv)
    if schema_errors:
        raise CandidateError(
            "analyses.tsv failed the pinned OpenGWASDB Analysis schema:\n  - "
            + "\n  - ".join(schema_errors)
        )
    return tables, trait_ontology_run


def render_candidate(
    pipeline: Pipeline, manifest: list, index: dict, tables: CandidateTables, trait_ontology_run: object,
) -> tuple[CandidateBundle | IncrementCandidate, CandidateTables]:
    """The candidate bundle, or Increment Bundle, from the rendered tables; written into the Work Root."""
    inventory_sha256 = record_files.sha256(pipeline.inventory_path)
    created_at = pipeline.args.created_at or now_utc()
    generator_version = "sha256:" + sha256_text(Path(__file__).read_bytes())
    commands = list(dict.fromkeys(pipeline.commands))
    try:
        receipt = read_resolution_receipt(pipeline.receipt_path)
    except CandidateError:
        receipt = None
    if isinstance(receipt, dict):
        resolver_block = receipt.get("resolver")
        recorded_argv = resolver_block.get("argv") if isinstance(resolver_block, dict) else None
        if isinstance(recorded_argv, list) and recorded_argv:
            commands = list(dict.fromkeys([*commands, " ".join(str(t) for t in recorded_argv)]))
        # A receipt written by another invocation (a separate resolve stage):
        # that command, then this one, in order (#557). The stage ran the
        # resolver, so its argv stays evidence in the receipt, not a command.
        invocation = resolver_block.get("invocation") if isinstance(resolver_block, dict) else None
        if isinstance(invocation, str) and invocation and invocation != pipeline.commands[0]:
            commands = [invocation, pipeline.commands[0]]
    receipt_sha256 = (
        sha256_file(pipeline.receipt_path) if pipeline.receipt_path.is_file() else None
    )

    sidecars = rendered_sidecars(tables)
    if pipeline.args.increment:
        verified = read_resolution_receipt(pipeline.receipt_path)
        resolver_block = verified.get("resolver") if isinstance(verified.get("resolver"), dict) else {}
        if not resolver_block.get("settings_digest") or not resolver_block.get("opengwasdb_version"):
            raise CandidateError(
                f"{pipeline.receipt_path} records no resolver settings_digest or opengwasdb_version"
            )
        increment_candidate = IncrementCandidate(
            store_id=pipeline.store_id,
            reason=pipeline.args.reason,
            commands=tuple(commands),
            analyses_tsv=tables.analyses_tsv,
            sidecars={**increment_sidecars(tables, pipeline.config), **pipeline.drop_sidecars},
            generator_version=generator_version,
            source_snapshot={
                "inventory_snapshot_id": pipeline.config.base.inventory_snapshot_id,
                "inventory_tsv_sha256": inventory_sha256,
                # Copies kept by content: the next run rewrites the Work Root's (review blocker 9).
                "preflight_report": str(pipeline.resolution_area.keep_evidence(pipeline.preflight_report_path)),
                "resolver_receipt": str(pipeline.resolution_area.keep_evidence(pipeline.receipt_path)),
                "resolver_receipt_sha256": receipt_sha256,
            },
            resolver=declared_resolver(pipeline, resolver_block),
            require_added=tuple(pipeline.args.require_added),
            created_at=created_at,
            replacements=increment_declarations(pipeline, "replacements"),
            readmissions=increment_declarations(pipeline, "readmissions"),
            drops=pipeline.drops,
            erratum=(
                {"issue": pipeline.args.erratum_issue or "", "text": pipeline.args.erratum_text or ""}
                if pipeline.args.erratum_issue or pipeline.args.erratum_text else None
            ),
            **selection_fields(pipeline.args.selection),
        )
        write_rendered_increment(increment_candidate, pipeline.rendered_path)
        print(f"Rendered increment: {pipeline.rendered_path}")
        return increment_candidate, tables

    candidate = CandidateBundle(
        store_id=pipeline.store_id,
        release=render_release_yaml(
            store_id=pipeline.store_id,
            config=pipeline.config,
            tables=tables,
            created_at=created_at,
            inventory_sha256=inventory_sha256,
            preflight_report=pipeline.preflight_report_path,
            index_summary=index,
            generator_version=generator_version,
            # The copy kept by content: a later resolve rewrites the Work Root's, and every
            # Increment is held to this one (review round 2).
            resolver_receipt_path=(pipeline.resolution_area.keep_evidence(pipeline.receipt_path)
                                   if receipt_sha256 else pipeline.receipt_path),
            resolver_receipt_sha256=receipt_sha256,
            manifest_rows=manifest,
        ),
        build=render_build_yaml(pipeline.store_id, pipeline.config),
        column_maps=render_column_maps(pipeline.config),
        analyses_tsv=tables.analyses_tsv,
        commands=commands,
        validation=render_validation_yaml(
            tables=tables,
            index_summary=index,
            validated_at=created_at,
            validator_name=MODULE,
            trait_ontology_mapping=trait_ontology_run.provenance(),
            completion=pipeline.config.completion,
        ),
        sidecars=sidecars | dict(tables.acquisition_evidence)
        | bundle_source_repairs(tables.acquisition_evidence, tables.analyses_tsv)
        | render_not_imputed_sidecar(pipeline.config, tables.analyses_tsv),
    )
    write_rendered(candidate, pipeline.rendered_path)
    print(f"Rendered: {pipeline.rendered_path}")
    return candidate, tables


def rendered_sidecars(tables: CandidateTables) -> dict[str, str]:
    """The per-Analysis sidecars a candidate's tables render, by file name."""
    return {
        "source_readiness.tsv": tables.source_readiness_tsv,
        "ancestry.tsv": tables.ancestry_tsv,
        "sd_estimation.tsv": tables.sd_estimation_tsv,
        "exclusions.tsv": tables.exclusions_tsv,
        "reference_overlap.tsv": tables.reference_overlap_tsv,
        "quality_checks.tsv": tables.quality_checks_tsv,
    # Only a release with targeted Analyses carries the target sidecar (#300).
    } | ({"analysis_targets.tsv": tables.analysis_targets_tsv} if tables.analysis_targets_tsv else {})


def increment_sidecars(tables: CandidateTables, config: CandidateConfiguration) -> dict[str, str]:
    """An Increment's sidecars: the rendered ones, the record of each repaired copy its rows read,
    and its own Observed-Only decisions.

    A replacement from a repaired copy carries its record, so the bundle stays rebuildable (#643).
    """
    return (
        rendered_sidecars(tables) | bundle_source_repairs(tables.acquisition_evidence, tables.analyses_tsv)
        | increment_not_imputed_sidecar(config, tables.analyses_tsv)
    )


def write_rendered_increment(candidate: IncrementCandidate, directory: Path) -> None:
    """Write the rendered increment into the Work Root for review, as `emit --increment --from` reads it."""
    staging = directory.with_name(directory.name + ".partial")
    shutil.rmtree(staging, ignore_errors=True)
    (staging / "sidecars").mkdir(parents=True)
    if candidate.analyses_tsv is not None:
        (staging / "analyses.tsv").write_text(candidate.analyses_tsv, encoding="utf-8")
    for name, text in candidate.sidecars.items():
        (staging / "sidecars" / name).write_text(text, encoding="utf-8")
    declaration = {
        "reason": candidate.reason,
        "created_at": candidate.created_at,
        "generator": {"version": candidate.generator_version},
        "source_snapshot": dict(candidate.source_snapshot or {}),
        "resolver": dict(candidate.resolver or {}),
        "require_added": list(candidate.require_added),
    }
    for key, declared in (("replacements", candidate.replacements), ("readmissions", candidate.readmissions)):
        if declared:
            declaration[key] = [dict(entry) for entry in declared]
    if candidate.drops:
        declaration["drops"] = [dict(drop) for drop in candidate.drops]
    if candidate.erratum:
        declaration["erratum"] = dict(candidate.erratum)
    (staging / "increment.yaml").write_text(render_yaml(declaration), encoding="utf-8")
    shutil.rmtree(directory, ignore_errors=True)
    staging.rename(directory)


def write_rendered(candidate: CandidateBundle, directory: Path) -> None:
    """Write the rendered bundle into the Work Root for review, replacing an earlier render.

    The files are the emitter's (``emit.render_yaml``), with the command log in
    ``release.yaml``; nothing here is a Release Bundle until ``emit`` checks it
    and moves it into the registry.
    """
    staging = directory.with_name(directory.name + ".partial")
    shutil.rmtree(staging, ignore_errors=True)
    (staging / "sidecars").mkdir(parents=True)
    release = dict(candidate.release)
    release["generator"] = {**dict(release.get("generator") or {}), "commands": list(candidate.commands)}
    (staging / "release.yaml").write_text(render_yaml(release), encoding="utf-8")
    (staging / "build.yaml").write_text(render_yaml(candidate.build), encoding="utf-8")
    (staging / "analyses.tsv").write_text(candidate.analyses_tsv, encoding="utf-8")
    if candidate.validation is not None:
        (staging / "validation.yaml").write_text(render_yaml(candidate.validation), encoding="utf-8")
    for name, text in candidate.sidecars.items():
        (staging / "sidecars" / name).write_text(text, encoding="utf-8")
    if candidate.column_maps:
        (staging / "column_maps").mkdir()
        for name, data in candidate.column_maps.items():
            (staging / "column_maps" / name).write_bytes(data)
    shutil.rmtree(directory, ignore_errors=True)
    staging.rename(directory)


def stage_emit(
    pipeline: Pipeline, candidate: CandidateBundle | IncrementCandidate, tables: CandidateTables,
    receipts: Sequence[Path] | None = None,
) -> Path:
    """Emit the candidate; ``receipts`` are a shared Hybrid Increment's, one per Source Collection."""
    for receipt_path in receipts if receipts is not None else (pipeline.receipt_path,):
        refuse_overridden_resolver(
            read_resolution_receipt(receipt_path),
            registry_root=pipeline.registry_root,
            repo_root=pipeline.repo_root,
        )
    if isinstance(candidate, IncrementCandidate):
        emitted = emit_increment(candidate, pipeline.registry_root,
                                 resolution_root=pipeline.resolution_area.root.parent)
        print(
            f"Increment of {pipeline.store_id} emitted to {emitted} as a candidate "
            f"({tables.included_rows} admitted, {tables.excluded_rows} refused)"
        )
        return emitted
    emitted = emit(candidate, pipeline.registry_root, resolution_root=pipeline.resolution_area.root.parent)
    print(
        f"Candidate {pipeline.store_id} emitted to {emitted} "
        f"({tables.included_rows} included, {tables.excluded_rows} excluded)"
    )
    if tables.exclusion_counts:
        print(
            "  exclusions: "
            + ", ".join(f"{k}={v}" for k, v in tables.exclusion_counts.items())
        )
    if tables.warnings:
        print("  review:")
        for warning in tables.warnings:
            print(f"    - {warning}")
    return emitted


def run(pipeline: Pipeline) -> Path | None:
    """Run ``--stage`` (or every stage), repeating only the in-memory steps a later stage needs."""
    stage = pipeline.args.stage
    every = stage == "all"
    if pipeline.args.increment:
        require_bundle_release_config(pipeline)
        pipeline.drops = declared_drops(pipeline)
        # Every Increment of a shared Hybrid names its Source Collections and their terms,
        # one or several (ADR 0046 §2, §6); the bundle, not the config, says it is one.
        if pipeline.args.collection_config or destination_ancestry(pipeline):
            return run_shared_increment(pipeline)
    # A shared Hybrid's first generation is its first admission: its collection's terms are
    # required, as an Increment's are (review round 2). Any recorded terms are judged too.
    if pipeline.config.base.redistribution is not None or (
            pipeline.config.base.shared_hybrid and not pipeline.args.increment):
        refusal = redistribution_refusal(pipeline.config, destination_posture(pipeline))
        if refusal:
            raise CandidateError(f"{pipeline.store_id}: {refusal}")
    if every or stage == "freeze":
        stage_freeze(pipeline)
    if every or stage == "preflight":
        stage_preflight(pipeline)
    if stage in ("freeze", "preflight"):
        return None
    ensure_preflight(pipeline)
    manifest, metadata = stage_prepare(pipeline)
    if every or stage == "resolve":
        stage_resolve(pipeline, manifest)
    if stage in ("prepare", "resolve"):
        return None
    records, index = stage_verify(pipeline, manifest)
    if stage == "verify":
        return None
    candidate, tables = stage_render(pipeline, manifest, metadata, records, index)
    if stage == "render":
        return None
    return stage_emit(pipeline, candidate, tables)


# ---------------------------------------------------------------------------
# A shared Hybrid's Increment: several Source Collections (ADR 0046 §1, §2, §6)
# ---------------------------------------------------------------------------


def destination_posture(pipeline: Pipeline) -> str:
    """The access posture of the Store the rows enter: an Increment's bundle's, else the config's."""
    if not pipeline.args.increment:
        return pipeline.config.access_posture
    b = bundle_module.load(pipeline.store_id, registry_root=pipeline.registry_root)
    return str(b.release.get("access_posture", "public"))


def destination_ancestry(pipeline: Pipeline) -> str | None:
    """The one ancestry an Increment's bundle declares it a shared Hybrid of, or ``None`` (ADR 0046 §1)."""
    b = bundle_module.load(pipeline.store_id, registry_root=pipeline.registry_root)
    return bundle_module.shared_hybrid_ancestry(b)


def redistribution_refusal(config: CandidateConfiguration, posture: str) -> str | None:
    """Why a Source Collection's rows may not enter a Store of ``posture`` under its recorded terms, or ``None``.

    Only ``permitted`` enters a public Store (ADR 0046 §6), judged by the Store the rows
    enter, not the collection's config. A collection that records no terms has none to
    admit it by, and terms dated after today were not read before the rows they admit.
    """
    base = config.base
    terms = base.redistribution
    if terms is None:
        return (
            f"Source Collection {base.source_collection_id!r} ({base.path}) records no redistribution terms "
            "(source_collection.redistribution): its terms, their URL, the date read and permitted, refused or "
            "unknown (ADR 0046 §6)"
        )
    if terms.read_on > date.today().isoformat():
        return (
            f"Source Collection {base.source_collection_id!r}'s redistribution terms record read_on "
            f"{terms.read_on}, a date still to come: terms are read before the rows they admit (ADR 0046 §6)"
        )
    if posture == "public" and terms.status != "permitted":
        return (
            f"Source Collection {base.source_collection_id!r}'s redistribution terms are {terms.status!r} "
            f"({terms.url}, read {terms.read_on}); only permitted enters a public Store, and having been in "
            "legacy OpenGWAS is not evidence (ADR 0046 §6)"
        )
    return None


def shared_increment_sources(pipeline: Pipeline) -> list[Pipeline]:
    """The Source Collections of a shared Hybrid's Increment, the bundle's own first (ADR 0046 §2).

    Refused, naming what is wrong: a Store whose own release config is not a shared Hybrid
    (every other Store keeps the one-source rule, §1); a ``--collection-config`` that does
    not declare itself one; two configs of one Source Collection; and a shared setting a
    collection's config declares differently from the bundle's.
    """
    own = pipeline.config
    ancestry = destination_ancestry(pipeline)
    if ancestry is None:
        raise CandidateError(
            f"{pipeline.store_id} is not a shared Hybrid: its bundle's release.yaml declares no shared_hybrid, so "
            f"it keeps the one-source rule and an Increment takes Analyses only from "
            f"{own.base.source_collection_id!r}; --collection-config names another Source Collection (ADR 0046 §1)"
        )
    if own.base.shared_hybrid and own.base.selection_superpopulation != ancestry:
        raise CandidateError(
            f"{pipeline.store_id} is a shared Hybrid of {ancestry}, and its release config selects "
            f"{own.base.selection_superpopulation!r} (ADR 0046 §1)"
        )
    if not own.base.shared_hybrid:
        raise CandidateError(
            f"{pipeline.store_id} is not a shared Hybrid: its release config {pipeline.args.config} does not "
            "declare shared_hybrid, so it keeps the one-source rule and an Increment takes Analyses only from "
            f"{own.base.source_collection_id!r}; --collection-config names another Source Collection "
            "(ADR 0046 §1)"
        )
    sources = [pipeline.source(pipeline._config_path())]
    for path in pipeline.args.collection_config:
        sources.append(pipeline.source(path))
    problems: list[str] = []
    seen: dict[str, Path] = {}
    for source in sources:
        base = source.config.base
        if not base.shared_hybrid:
            problems.append(f"{base.path} does not declare shared_hybrid, so it is no source of a shared Hybrid")
        if base.source_collection_id in seen:
            problems.append(
                f"{base.path} and {seen[base.source_collection_id]} both name Source Collection "
                f"{base.source_collection_id!r}; one collection is one source"
            )
        seen.setdefault(base.source_collection_id, base.path)
    for source in sources[1:]:
        problems += [
            f"{source.config.base.source_collection_id!r} does not share the bundle's policy: {difference}"
            for difference in shared_policy_differences(own, source.config)
        ]
        # Each collection's resolver build, before anything resolves, whether or not the roster
        # draws on the bundle's own collection (review round 2).
        if pipeline.recorded_build is None:
            continue
        try:
            moved = require_build_agreement(
                pipeline.recorded_build, resolver_tool_identity(source.config), what=f"{pipeline.store_id}'s bundle",
                lists=pipeline.variant_lists)
        except CandidateError as exc:
            problems.append(f"{source.config.base.source_collection_id!r}: {exc}")
            continue
        if moved != pipeline.build_review:
            problems.append(f"{source.config.base.source_collection_id!r} resolves with another build than "
                            f"{own.base.source_collection_id!r}; one Increment is resolved by one")
    if problems:
        raise CandidateError(
            f"{pipeline.store_id}: a shared Hybrid's Increment shares one policy (ADR 0046 §2):\n  - "
            + "\n  - ".join(problems)
        )
    return sources


def split_roster(pipeline: Pipeline, sources: Sequence[Pipeline]) -> dict[str, tuple[str, ...]]:
    """Each Source Collection's share of the roster: the ids its frozen inventory holds.

    Refused, naming them: an id no inventory holds, an id two inventories hold (one
    ``analysis_id`` is one Analysis, from one collection), and a declared replacement or
    re-admission the roster does not list.
    """
    listed = read_selection(pipeline.args.selection)
    holders: dict[str, list[str]] = {}
    checksums: dict[tuple[str, str], str] = {}
    for source in sources:
        collection = source.config.base.source_collection_id
        for row in read_inventory(source.inventory_path):
            holders.setdefault(row.analysis_id, []).append(collection)
            if row.sha256:
                checksums[(collection, row.analysis_id)] = row.sha256
    declared = {
        a for entry in (*increment_declarations(pipeline, "replacements"), *increment_declarations(pipeline, "readmissions"))
        for a in entry["analysis_ids"]
    }
    problems = []
    if unknown := [a for a in listed if a not in holders]:
        problems.append(f"not in any frozen Source Inventory: {unknown[:10]}")
    if twice := [f"{a} ({' and '.join(holders[a])})" for a in listed if len(holders.get(a, ())) > 1]:
        problems.append(f"held by two Source Collections, so their source is ambiguous: {twice[:10]}")
    if off_roster := sorted(declared - set(listed)):
        problems.append(f"declared but not in the selection: {off_roster[:10]}")
    # One file under two ids is one study twice, whichever collections hold it: alias review.
    by_sum: dict[str, list[str]] = {}
    for analysis_id in listed:
        for collection in holders.get(analysis_id, ()):
            if (collection, analysis_id) in checksums:
                by_sum.setdefault(checksums[(collection, analysis_id)], []).append(f"{analysis_id} ({collection})")
    if twins := [" and ".join(named) for named in by_sum.values() if len(named) > 1]:
        problems.append(
            f"whose files are the same bytes under two ids, which go to alias review, not in as two Analyses: "
            f"{twins[:10]}"
        )
    if problems:
        raise CandidateError(f"{pipeline.store_id}: the selection lists Analyses " + "; ".join(problems))
    return {
        source.config.base.source_collection_id: tuple(
            a for a in listed if holders[a] == [source.config.base.source_collection_id]
        )
        for source in sources
    }


def merge_tables(texts: Sequence[str], what: str, *, renumber: bool = False) -> str:
    """One TSV from several Source Collections' renders of it, in order.

    Each is one header and its rows. The headers are one, except that each may end with the
    columns its own rows brought at their first use (``FIRST_USE_ROW_COLUMNS``): the table has
    them all, in that order, and another collection's rows hold each one's default.
    ``renumber`` gives ``analysis_index`` the merged order.
    """
    parsed = []
    for text in texts:
        if not text:
            continue
        lines = text.rstrip("\n").split("\n")
        parsed.append((lines[0].split("\t"), [line.split("\t") for line in lines[1:]]))
    if not parsed:
        return ""
    headers = [found for found, _ in parsed]
    shared = len(os.path.commonprefix(headers))
    brought = [column for column in FIRST_USE_ROW_COLUMNS if any(column in found[shared:] for found in headers)]
    header = [*headers[0][:shared], *brought]
    for found in headers:
        if found[shared:] != [column for column in brought if column in found[shared:]]:
            raise CandidateError(
                f"{what}: two Source Collections render it with different columns ({found} and {header}), "
                "so their rows cannot be one table"
            )
    rows = [
        [dict(zip(found, row)).get(column, FIRST_USE_ROW_COLUMNS.get(column, "")) for column in header]
        for found, body in parsed for row in body
    ]
    if renumber and "analysis_index" in header:
        at = header.index("analysis_index")
        for number, row in enumerate(rows):
            row[at] = str(number)
    return "\n".join("\t".join(line) for line in [header, *rows]) + "\n"


def render_source_collections(rendered: Sequence[tuple[Pipeline, CandidateTables]]) -> str:
    """``sidecars/source_collections.tsv``: each row's ``analysis_id`` and the Source Collection it came from."""
    lines = ["\t".join(increment_module.SOURCE_COLLECTIONS_COLUMNS)]
    for source, tables in rendered:
        header, *rows = tables.analyses_tsv.rstrip("\n").split("\n")
        at = header.split("\t").index("analysis_id")
        lines += [f"{row.split(chr(9))[at]}\t{source.config.base.source_collection_id}" for row in rows]
    return "\n".join(lines) + "\n"


def share_cores(cores: int, sizes: Sequence[int]) -> list[int]:
    """`cores` split over runs of `sizes` Analyses: in proportion, at least one each, and never more in all."""
    total = sum(sizes) or 1
    shares = [max(1, cores * size // total) for size in sizes]
    while sum(shares) > max(cores, len(sizes)):
        shares[shares.index(max(shares))] -= 1
    return shares


def resolve_concurrently(runs: Sequence[tuple["Pipeline", list]]) -> None:
    """Resolve each Source Collection's share at once (ADR 0046 §2): each in its own Resolution Area.

    Each run holds its own area's lock and writes its own log and receipt, so they share nothing.
    Most of a small run is the resolver loading its references, so running them one after another
    left all but one core idle (S4's real 10-row Increment: 4 and 5 minutes, one after the other).
    The cores are split by each run's share of the roster, so together they use what one would.
    """
    if len(runs) == 1:
        stage_resolve(*runs[0])
        return
    for (source, manifest), cores in zip(runs, share_cores(runs[0][0].cores, [len(m) for _s, m in runs])):
        source.cores = cores
    with ThreadPoolExecutor(max_workers=len(runs)) as pool:
        futures = [pool.submit(stage_resolve, source, manifest) for source, manifest in runs]
        for future in futures:
            future.result()


def run_shared_increment(pipeline: Pipeline) -> Path | None:
    """``run`` for a shared Hybrid's Increment: each Source Collection's stages, then one Increment Bundle."""
    stage = pipeline.args.stage
    every = stage == "all"
    sources = shared_increment_sources(pipeline)
    for source in sources:
        if every or stage == "freeze":
            stage_freeze(source)
        if every or stage == "preflight":
            stage_preflight(source)
    if stage in ("freeze", "preflight"):
        return None
    for source in sources:
        ensure_preflight(source)
    shares = split_roster(pipeline, sources)
    taking = [source for source in sources if shares[source.config.base.source_collection_id]]
    if idle := [source.config.base.path.name for source in sources[1:] if source not in taking]:
        raise CandidateError(
            f"{pipeline.store_id}: the selection takes no Analysis from {', '.join(idle)}; name only the "
            "Source Collections the Increment takes rows from"
        )
    posture = destination_posture(pipeline)
    refusals = [refusal for source in taking if (refusal := redistribution_refusal(source.config, posture))]
    if refusals:
        raise CandidateError(f"{pipeline.store_id}: " + "; ".join(refusals))
    prepared = [
        (source, *stage_prepare(source, shares[source.config.base.source_collection_id])) for source in taking
    ]
    if every or stage == "resolve":
        resolve_concurrently([(source, manifest) for source, manifest, _metadata in prepared])
    if stage in ("prepare", "resolve"):
        return None
    verified = [(source, manifest, metadata, *stage_verify(source, manifest)) for source, manifest, metadata in prepared]
    if stage == "verify":
        return None
    rendered = [
        (source, render_tables(source, manifest, metadata, records, index)[0])
        for source, manifest, metadata, records, index in verified
    ]
    candidate, tables = render_shared_increment(pipeline, rendered)
    if stage == "render":
        return None
    return stage_emit(pipeline, candidate, tables, receipts=[source.receipt_path for source, _ in rendered])


def render_shared_increment(
    pipeline: Pipeline, rendered: Sequence[tuple[Pipeline, CandidateTables]]
) -> tuple[IncrementCandidate, CandidateTables]:
    """One Increment Bundle from each Source Collection's tables (ADR 0046 §2).

    Its rows are each collection's, in order, under the parent's header;
    ``source_snapshot.sources`` lists each collection with its frozen inventory, its
    preflight report and resolution receipt, its settings digest, the digest of its own
    tables and its redistribution terms; ``sidecars/source_collections.tsv`` names each
    row's collection. The shared policy's digest is the bundle's config's.
    """
    receipts = []
    for source, _tables in rendered:
        receipt = read_resolution_receipt(source.receipt_path)
        resolver_block = receipt.get("resolver") if isinstance(receipt.get("resolver"), dict) else {}
        if not resolver_block.get("settings_digest") or not resolver_block.get("opengwasdb_version"):
            raise CandidateError(f"{source.receipt_path} records no resolver settings_digest or opengwasdb_version")
        receipts.append(resolver_block)
    engines = {(r["opengwasdb_version"], r.get("opengwasdb_git_hash")) for r in receipts}
    if len(engines) != 1:
        raise CandidateError(
            f"{pipeline.store_id}: the Source Collections were resolved by different engines {sorted(engines)}; "
            "a shared Hybrid's Increment is resolved by one (ADR 0046 §2)"
        )
    (version, git_hash), = engines
    # A resolve stage another invocation ran, then this one, then each resolver run (#557).
    commands = list(dict.fromkeys([
        *(r["invocation"] for r in receipts if isinstance(r.get("invocation"), str) and r["invocation"]),
        pipeline.commands[0],
        *(" ".join(str(t) for t in r["argv"]) for r in receipts if isinstance(r.get("argv"), list) and r["argv"]),
    ]))
    analyses = merge_tables([tables.analyses_tsv for _source, tables in rendered], "analyses.tsv", renumber=True)
    each = [increment_sidecars(tables, source.config) for source, tables in rendered]
    not_imputed = Path(bundle_module.NOT_IMPUTED_SIDECAR).name
    sidecars = {
        name: merge_tables([own.get(name, "") for own in each], name)
        for name in dict.fromkeys(name for own in each for name in own) if name != not_imputed
    }
    # Each collection's Observed-Only decisions for its own rows: one table (review blocker 5).
    decided = {a: r for own in each if not_imputed in own for a, r in json.loads(own[not_imputed]).items()}
    if decided:
        sidecars[not_imputed] = bundle_module.render_not_imputed(decided).decode("utf-8")
    sidecars[increment_module.SOURCE_COLLECTIONS_SIDECAR] = render_source_collections(rendered)
    sources = []
    for (source, tables), resolver_block in zip(rendered, receipts):
        base = source.config.base
        sources.append({
            "source_collection_id": base.source_collection_id,
            "inventory_snapshot_id": base.inventory_snapshot_id,
            "inventory_tsv_sha256": record_files.sha256(source.inventory_path),
            "preflight_report": str(source.resolution_area.keep_evidence(source.preflight_report_path)),
            "resolver_receipt": str(source.resolution_area.keep_evidence(source.receipt_path)),
            "resolver_receipt_sha256": sha256_file(source.receipt_path),
            "resolver": {"argv": resolver_block.get("argv"), "settings_digest": resolver_block["settings_digest"],
                         **({"settings_formula": resolver_block["settings_formula"]}
                            if "settings_formula" in resolver_block else {})},
            "collection_policy_digest": collection_policy_digest(source.config),
            "redistribution": base.redistribution.as_dict() if base.redistribution is not None else None,
            "rows": tables.included_rows + tables.excluded_rows,
        })
    candidate = IncrementCandidate(
        store_id=pipeline.store_id,
        reason=pipeline.args.reason,
        commands=tuple(commands),
        analyses_tsv=analyses,
        sidecars={**sidecars, **pipeline.drop_sidecars},
        generator_version="sha256:" + sha256_text(Path(__file__).read_bytes()),
        source_snapshot={
            "shared_policy_digest": shared_policy_digest(pipeline.config),
            "sources": sources,
        },
        resolver={"opengwasdb_version": version, "opengwasdb_git_hash": git_hash,
                  **({"build_review": pipeline.build_review} if pipeline.build_review else {})},
        require_added=tuple(pipeline.args.require_added),
        created_at=pipeline.args.created_at or now_utc(),
        replacements=increment_declarations(pipeline, "replacements"),
        readmissions=increment_declarations(pipeline, "readmissions"),
        drops=pipeline.drops,
        erratum=(
            {"issue": pipeline.args.erratum_issue or "", "text": pipeline.args.erratum_text or ""}
            if pipeline.args.erratum_issue or pipeline.args.erratum_text else None
        ),
        **selection_fields(pipeline.args.selection),
    )
    write_rendered_increment(candidate, pipeline.rendered_path)
    print(
        f"Rendered increment: {pipeline.rendered_path} ("
        + ", ".join(f"{s['source_collection_id']}={s['rows']}" for s in sources) + " rows)"
    )
    first = rendered[0][1]
    return candidate, replace(
        first,
        included_rows=sum(tables.included_rows for _source, tables in rendered),
        excluded_rows=sum(tables.excluded_rows for _source, tables in rendered),
    )


def operator_command(argv: Sequence[str]) -> str:
    """Render the invocation this process is carrying out, for the command log."""
    return shlex.join(["python3", "-m", MODULE, *argv])


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        pipeline = Pipeline(
            args, Path(args.repo_root).resolve(), operator_command(raw_argv)
        )
    except (PreflightConfigError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    try:
        if args.print_shared_declaration:
            if not pipeline.config.base.shared_hybrid:
                raise CandidateError(f"{pipeline.config.base.path} does not declare shared_hybrid: true")
            print(render_yaml({"shared_hybrid": shared_hybrid_declaration(pipeline.config)}), end="")
            return 0
        run(pipeline)
    except (
        CandidateError, EmitError, InventoryError, PreflightConfigError, ResolutionAreaError
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
