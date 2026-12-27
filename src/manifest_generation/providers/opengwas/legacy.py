"""The legacy OpenGWAS Source Collection (``opengwas-ieu-ab``) for OGS-00011's splice (#647).

One command, four steps, run in order:

    pixi run opengwas-legacy snapshot          # copy and checksum the data session's tables
    pixi run opengwas-legacy connectors        # Source Metadata Table, Acquisition Manifest, derived tables
    pixi run opengwas-legacy place-reviewed    # check and place the reviewed rows, when they exist
    pixi run opengwas-legacy lacks --registry-root <a registry where OGS-00011 is shared>

``snapshot`` (``legacy_inputs.take_snapshot``) copies the splice list, the pilot, the triage,
the legacy metadata, the PubMed proposals and the effect-scale screen into the generator
directory's ``inputs/``, with their checksums.

``connectors`` reads only that snapshot. It writes the Source Metadata Table
(``source_metadata_adapter``) and the Acquisition Manifest (``write_acquisition_manifest``) of
every legacy study the splice list takes, into ``<out-dir>/<taken_on>/``, and the two tables the
snapshot decides into the generator directory: ``not-imputed.json`` (the splice list's
``not_imputed`` ``yes``) and ``pgc-ssgac.tsv`` (the triage's PGC and SSGAC studies, the
datasets the owner's ruling of 26 December 2026 named). It then points the release config at the
new connectors and at snapshot id ``opengwas-ieu-ab-<taken_on>``; the pipeline's ``freeze``
stage freezes it.

``place-reviewed`` (``legacy_inputs.place_reviewed_rows``) checks and copies the data session's
reviewed tables beside the release config.

``lacks`` names every study that lacks something the registry needs before it can be resolved,
and by what, using the pipeline's own checks: the resolver manifest's refusals (a scale
verdict for its file, a decided repair, a panel-filled study's ancestry, a MAF override), a
panel-filled file with no direction check for its bytes (``orientation_unreviewed``), a source
ancestry label ADR 0046 §5 keeps out on its fit alone, and an acquisition that is not ready. It
also lists what does not stop resolution but is missing or predicted: a Top Hits hold the
screen found and no ``hits_decisions`` row settles (the engine decides at resolution), an
unmapped trait, a sparse file the not-imputed table does not name, and absent metadata. It writes
``lacks.tsv`` (one row per study with anything to say) and ``ready.tsv`` (the roster of studies
with no hold), and reads no association row.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any, Sequence

import yaml

from manifest_generation import REPO_ROOT
from manifest_generation.providers.opengwas import legacy_inputs
from manifest_generation.providers.opengwas.legacy_inputs import (
    DEFAULT_ORIGIN,
    GENERATOR_DIR,
    LegacyInputError,
    Snapshot,
    load_snapshot,
)
from manifest_generation.providers.opengwas.source_metadata_adapter import write_source_metadata_table
from manifest_generation.providers.opengwas.write_acquisition_manifest import (
    default_workers,
    write_acquisition_manifest,
)
from manifest_generation.source_inventory import InventoryError

SOURCE_COLLECTION_ID = "opengwas-ieu-ab"
CONFIG = GENERATOR_DIR / "release-legacy-eur-hybrid.yaml"
DEFAULT_CONNECTORS = Path("/data/opengwasdb/raw/opengwas-ieu-ab/connectors")
#: Below this many rows a file is listed for the not-imputed decision when the table does not
#: name it. A listing, never a decision: the data session decides what is sparse.
SPARSE_ROWS = 1_000_000
#: The triage's terms groups the owner's ruling of 26 December 2026 named (ADR 0046 §6).
CONSORTIUM_TERMS = ("PGC", "SSGAC")


def snapshot_id(snapshot: Snapshot) -> str:
    return f"{SOURCE_COLLECTION_ID}-{snapshot.taken_on}"


def splice_ids(snapshot: Snapshot) -> list[str]:
    return [r["analysis_id"] for r in snapshot.tables["splice-list.tsv"] if r["set"] == "ieu" and r["status"] == "in"]


def not_imputed_table(snapshot: Snapshot) -> dict[str, str]:
    """``analysis_id -> reason`` for each legacy study the splice list marks not imputed."""
    taken = set(splice_ids(snapshot))
    triage = {r["id"]: r for r in snapshot.tables["ieu-ab-triage.tsv"]}
    table = {}
    for row in snapshot.tables["splice-list.tsv"]:
        if row["analysis_id"] in taken and row["not_imputed"] == "yes":
            why = triage.get(row["analysis_id"], {}).get("reason", "")
            table[row["analysis_id"]] = (
                f"a sparse legacy source{': ' + why if why else ''}; marked not imputed on the splice list "
                f"(#647, inputs taken {snapshot.taken_on}), so completion leaves it Observed-Only (ADR 0046 §3)"
            )
    return dict(sorted(table.items()))


def consortium_terms_table(snapshot: Snapshot) -> list[dict[str, str]]:
    taken = set(splice_ids(snapshot))
    return [
        {"analysis_id": r["id"], "terms_group": r["terms_group"], "consortium": r["consortium"]}
        for r in sorted(snapshot.tables["ieu-ab-triage.tsv"], key=lambda r: r["id"])
        if r["id"] in taken and r["terms_group"] in CONSORTIUM_TERMS
    ]


def point_config(config: Path, *, snapshot: str, table: Path, manifest: Path) -> None:
    """Point the release config's collection at a snapshot and its connectors, changing nothing else."""
    text = config.read_text(encoding="utf-8")
    replacements = (
        (r"(\n    snapshot_id: ).*", rf"\g<1>{snapshot}"),
        (r"(\n    source_metadata_table: ).*", rf"\g<1>{table}"),
        (r"(\n    acquisition_manifest: ).*", rf"\g<1>{manifest}"),
    )
    for pattern, replacement in replacements:
        text, found = re.subn(pattern, replacement, text, count=1)
        if found != 1:
            raise LegacyInputError(f"{config}: cannot find the line {pattern!r} to point at the new connectors")
    config.write_text(text, encoding="utf-8")


def write_connectors(snapshot: Snapshot, out_dir: Path, *, workers: int, config: Path | None = CONFIG) -> dict[str, Any]:
    directory = Path(out_dir) / snapshot.taken_on
    directory.mkdir(parents=True, exist_ok=True)
    table = directory / f"{SOURCE_COLLECTION_ID}.source-metadata.tsv"
    manifest = directory / f"{SOURCE_COLLECTION_ID}.acquisition-manifest.tsv"
    derived = write_source_metadata_table(snapshot, table)
    ids = [row["source_analysis_id"] for row in derived.rows]
    acquired, lineage = write_acquisition_manifest(snapshot, ids, manifest, workers=workers)
    generator = snapshot.directory.parent
    (generator / "not-imputed.json").write_text(
        json.dumps(not_imputed_table(snapshot), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with (generator / "pgc-ssgac.tsv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, ["analysis_id", "terms_group", "consortium"], delimiter="\t",
                                lineterminator="\n")
        writer.writeheader()
        writer.writerows(consortium_terms_table(snapshot))
    if config is not None:
        point_config(config, snapshot=snapshot_id(snapshot), table=table, manifest=manifest)
    not_ready = {a.analysis_id: a.row["error"] for a in acquired if a.row["status"] != "ok"}
    return {"table": table, "manifest": manifest, "pass_lineage": lineage, "rows": len(ids),
            "not_ready": not_ready, "missing": {k: len(v) for k, v in derived.missing.items()}}


# ---------------------------------------------------------------------------
# What each study lacks
# ---------------------------------------------------------------------------


def lacks(config_path: Path, store_id: str, registry_root: Path, *, repo_root: Path = REPO_ROOT) -> list[dict[str, str]]:
    """One row per study in the collection's frozen inventory: ``holds`` and ``notes``.

    ``holds`` are what stop the study from being resolved into the Increment, or what excludes it
    there whatever its record says; ``notes`` are what is missing or predicted but stops nothing.
    """
    from manifest_generation.candidate_workflow import (
        CandidateError,
        analysis_panel_fill,
        derive_resolver_manifest,
        load_candidate_configuration,
        read_analysis_metadata,
        trait_sources,
    )
    from manifest_generation.generate_candidate import published_sources
    from manifest_generation.source_inventory import read_inventory
    from manifest_generation.source_ancestry import load_source_label_translation
    from manifest_generation.trait_ontology_mapping import (
        TraitOntologyMappingMethod,
        load_canonical_trait_mapping_table,
        map_trait_ontologies,
    )

    config = load_candidate_configuration(config_path, repo_root)
    base = config.base
    rows = read_inventory(base.inventory_path)
    ready = [row for row in rows if row.ready]
    metadata = read_analysis_metadata(base.inventory_provenance_path, [row.analysis_id for row in ready])
    published = published_sources(store_id, registry_root)
    imprecise = load_source_label_translation(repo_root).imprecise
    screen = {}
    if base.effect_scale_screen_path is not None:
        with base.effect_scale_screen_path.open(encoding="utf-8") as handle:
            screen = {r["analysis_id"]: r for r in csv.DictReader(handle, delimiter="\t")}
    derivations = _derivations(base.inventory_provenance_path)
    mapped = map_trait_ontologies(trait_sources(metadata), load_canonical_trait_mapping_table(
        base.canonical_trait_mapping_table)).mappings
    # The resolver manifest's refusals, as an Increment's prepare stage finds them: one call over
    # every ready row, since the reviewed tables are checked against the rows a run resolves. A
    # study that stops the whole call (a p-value test its label needs) is held and set aside.
    refusals: dict[str, str] = {}
    remaining = list(ready)
    while remaining:
        try:
            manifest = derive_resolver_manifest(remaining, config, metadata, adds_to_store=True, published=published)
        except CandidateError as exc:
            named = next((row for row in remaining if str(exc).startswith(f"{row.analysis_id}:")), None)
            if named is None:
                raise
            refusals[named.analysis_id] = _short(str(exc), named.analysis_id)
            remaining.remove(named)
            continue
        refusals.update({entry.analysis_id: _short(entry.refusal, entry.analysis_id) for entry in manifest if entry.refusal})
        break
    report: list[dict[str, str]] = []
    for row in rows:
        holds: list[str] = []
        notes: list[str] = []
        resolved = metadata.get(row.analysis_id)
        if not row.ready:
            holds.append(f"a usable file ({row.readiness_status}: {row.error})")
        else:
            if row.analysis_id in refusals:
                holds.append(refusals[row.analysis_id])
            fill = analysis_panel_fill(row, resolved)
            check = config.direction_checks.get(row.analysis_id)
            if fill is not None and row.analysis_id not in config.reviewed_exclusions:
                if check is None or check.source_sha256 != row.sha256:
                    holds.append("a direction check for its file (release_policy.direction_checks, ADR 0046 §8): "
                                 "panel frequencies, so it is excluded as orientation_unreviewed without one")
                elif check.outcome == "failed":
                    holds.append("its direction check failed: it is excluded as orientation_failure")
            label = resolved.source_ancestry_label if resolved else ""
            if label in imprecise and row.analysis_id not in config.reviewed_exclusions:
                holds.append(f"a reviewer's admission (ADR 0046 §5): its source label is {label!r}, so it does "
                             "not enter a single-ancestry Hybrid on its fit alone, and the registry has no table "
                             "that records an admission")
            if row.analysis_id in config.reviewed_exclusions:
                notes.append("excluded by release_policy.reviewed_exclusions")
            hits = screen.get(row.analysis_id, {})
            if hits.get("hits_status") == "hold" and row.analysis_id not in config.hits_decisions:
                holds.append(
                    f"a hits decision (release_policy.hits_decisions): the screen holds its Top Hits "
                    f"({hits.get('hits_disagree_beta_se')} by beta/SE only, {hits.get('hits_disagree_p')} by P only), "
                    "and resolution excludes such a file as effect_consistency_refused or hits_disagree_unreviewed")
            decision = config.effect_scale_decisions.get(row.analysis_id)
            if (row.study_design == "case-control" and resolved is not None
                    and not (decision is not None and decision.counts)
                    and not (resolved.n_cases and resolved.n_controls)):
                holds.append("case and control counts (n_cases and n_controls on its effect_scale_decisions row): "
                             "its metadata gives none, so it is excluded as missing_case_control_counts")
            if mapped[row.analysis_id].method == TraitOntologyMappingMethod.UNMAPPED:
                notes.append("trait ontology: unmapped (no legacy term, no exact label in the canonical table)")
            written = _rows_written(derivations.get(row.analysis_id, []))
            if written is not None and written < SPARSE_ROWS and row.analysis_id not in config.not_imputed:
                notes.append(f"sparse ({written:,} rows) and not in not_imputed: is it imputed?")
            if resolved is not None:
                for name, value in (("PubMed ID", resolved.publication_pmid), ("first author", resolved.first_author)):
                    if not value:
                        notes.append(f"missing {name}")
            if not row.sample_size:
                holds.append("a sample size (the resolver needs N)")
        if holds or notes:
            report.append({"analysis_id": row.analysis_id, "trait": row.trait, "holds": "; ".join(holds),
                           "notes": "; ".join(notes)})
    return report


def _short(refusal: str, analysis_id: str) -> str:
    text = refusal.removeprefix("refusing to resolve:").strip().removeprefix("- ").strip()
    return text.removeprefix(f"{analysis_id}: ")


def _derivations(provenance_path: Path) -> dict[str, list[dict[str, Any]]]:
    """The pass lineage's derivations, through the frozen inventory's provenance, or ``{}``."""
    try:
        provenance = yaml.safe_load(provenance_path.read_text(encoding="utf-8")) or {}
        lineage = provenance["acquisition_manifest"]["original"]["pass_lineage"]
        return (yaml.safe_load(Path(lineage["path"]).read_text(encoding="utf-8")) or {}).get("derivations", {})
    except (OSError, KeyError, TypeError):
        return {}


def _rows_written(steps: Sequence[dict[str, Any]]) -> int | None:
    lifts = [s for s in steps if s["step"] == "lift"]
    if not lifts:
        return None
    total = 0
    for lift in lifts:
        record = json.loads(Path(lift["record"]).read_text(encoding="utf-8"))
        total += int(record["rows_written"])
    return total


def write_lacks(report: Sequence[dict[str, str]], all_ids: Sequence[str], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    lacks_path, ready_path = out_dir / "lacks.tsv", out_dir / "ready.tsv"
    with lacks_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, ["analysis_id", "trait", "holds", "notes"], delimiter="\t",
                                lineterminator="\n")
        writer.writeheader()
        writer.writerows(report)
    held = {r["analysis_id"] for r in report if r["holds"]}
    ready_path.write_text("analysis_id\n" + "".join(f"{a}\n" for a in all_ids if a not in held), encoding="utf-8")
    return lacks_path, ready_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    snap = commands.add_parser("snapshot", help="copy and checksum the data session's tables")
    snap.add_argument("--from", dest="origin", type=Path, default=DEFAULT_ORIGIN)
    snap.add_argument("--out", type=Path, default=GENERATOR_DIR / "inputs")
    conn = commands.add_parser("connectors", help="write the connectors from the snapshot")
    conn.add_argument("--inputs", type=Path, default=GENERATOR_DIR / "inputs")
    conn.add_argument("--out-dir", type=Path, default=DEFAULT_CONNECTORS)
    conn.add_argument("--workers", type=int, default=default_workers())
    conn.add_argument("--config", type=Path, default=CONFIG, help="the release config to point at them")
    place = commands.add_parser("place-reviewed", help="check and place the reviewed rows")
    place.add_argument("--from", dest="origin", type=Path, default=DEFAULT_ORIGIN / "reviewed-rows")
    place.add_argument("--inputs", type=Path, default=GENERATOR_DIR / "inputs")
    place.add_argument("--config", type=Path, default=CONFIG, help="the release config to name the tables in")
    report = commands.add_parser("lacks", help="name every study that lacks something the registry needs")
    report.add_argument("--config", type=Path, default=CONFIG)
    report.add_argument("--store-id", default="OGS-00011")
    report.add_argument("--registry-root", type=Path, default=REPO_ROOT / "stores")
    report.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            record = legacy_inputs.take_snapshot(args.origin, args.out)
            print(f"Snapshot of {args.origin} in {args.out} ({record})")
        elif args.command == "connectors":
            snapshot = load_snapshot(args.inputs)
            written = write_connectors(snapshot, args.out_dir, workers=args.workers, config=args.config)
            print(yaml.safe_dump({k: str(v) if isinstance(v, Path) else v for k, v in written.items()},
                                 sort_keys=False))
        elif args.command == "place-reviewed":
            snapshot = load_snapshot(args.inputs)
            record = legacy_inputs.place_reviewed_rows(
                args.origin, args.inputs.parent, splice_ids(snapshot),
                screen=snapshot.tables["effect-scale-screen.tsv"], config=args.config)
            print(yaml.safe_dump(record, sort_keys=False))
        else:
            rows = lacks(args.config, args.store_id, args.registry_root)
            from manifest_generation.candidate_workflow import load_candidate_configuration
            from manifest_generation.source_inventory import read_inventory

            base = load_candidate_configuration(args.config, REPO_ROOT).base
            ids = [r.analysis_id for r in read_inventory(base.inventory_path)]
            lacks_path, ready_path = write_lacks(rows, ids, args.out_dir)
            held = sum(1 for r in rows if r["holds"])
            print(f"{len(ids)} studies: {held} held, {len(ids) - held} ready. {lacks_path}, {ready_path}")
    except (InventoryError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
