"""The legacy OpenGWAS Source Collections: ``opengwas-ieu-ab`` for OGS-00011's splice, ``opengwas-legacy-eas`` for OGS-00032's (#647).

Each collection is one release config in a folder of its own, and a command works on the one ``--config`` names (the
European one without it): the collection's id, its inputs (``inputs/`` beside the config) and its
connectors (``/data/opengwasdb/raw/<collection id>/connectors``) follow from that config.

Three commands, run in order, and the splice's tables:

    pixi run opengwas-legacy refresh           # inputs, connectors and inventory, swapped in whole
    pixi run opengwas-legacy place-reviewed --from <reviewed-rows folder> [--from ...]
    pixi run opengwas-legacy lacks --registry-root <a registry where OGS-00011 is shared>
    pixi run opengwas-legacy splice-tables --out <dir> --config <the bundle's release config> ...

``refresh`` (:func:`refresh`) builds a complete new set beside the old one and switches to it in
one step. It copies the data session's tables (``legacy_inputs.take_snapshot``) into
``inputs/<digest>/``, named by their checksums, with the two tables the copy decides:
``not-imputed.json`` (:func:`not_imputed_table`) and ``pgc-ssgac.tsv`` (the triage's PGC and
SSGAC studies, the datasets the owner's ruling of 26 December 2026 named). It writes the Source
Metadata Table (``source_metadata_adapter``) and the Acquisition Manifest
(``write_acquisition_manifest``) from that copy, into ``<connectors>/<snapshot id>/``. The
snapshot id is ``<collection id>-<digest>``, the digest of the inputs and of both connector files,
so a changed list or a changed file is always a new snapshot and the same content is always the
same one. It freezes that inventory from a staged copy of the release config pointed at the new
set, and only then replaces the release config with it (``os.replace``): an interruption at any
earlier point leaves the release config, and the set it names, as they were. Once switched, the
inputs copies and frozen inventories the config no longer names are removed; connector
directories, which a frozen inventory names, are kept.

``place-reviewed`` (``legacy_inputs.place_reviewed_rows``) checks and copies the data session's
reviewed tables beside the release config.

``lacks`` names every study that lacks something the registry needs before it can be resolved,
and by what, using the pipeline's own checks: the resolver manifest's refusals (a scale
verdict for its file, a decided repair, a panel-filled study's ancestry, a MAF override), a
panel-filled file with no direction check for its bytes (``orientation_unreviewed``), a file whose
`info` column no score declaration names, a source
ancestry label ADR 0046 §5 excludes without a reviewed admission, Top Hits the screen holds, a
log-odds study with no counts, and an acquisition that is not ready. It also lists what is
missing but stops nothing: an unmapped trait, an original effect unit it cannot read, absent
metadata, and a file with few rows that no source designates not imputed (a low row count alone
is not a designation: ADR 0046 §3, the orchestrator's ruling of 27 December 2026). It writes ``lacks.tsv`` (one row per study
with anything to say) and ``ready.tsv`` (the roster of studies with no hold), and reads no
association row.

``splice-tables`` (``splice_tables``) derives the Increment's roster, re-admissions and
replacements from the splice list, the bundle's reviewed decisions and the published bundle.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Sequence

import yaml

from manifest_generation import REPO_ROOT
from manifest_generation.providers.opengwas import legacy_inputs
from manifest_generation.providers.opengwas.legacy_inputs import (
    DEFAULT_ORIGIN,
    GENERATOR_DIR,
    LEGACY_SETS,
    LegacyInputError,
    Snapshot,
    load_snapshot,
)
from manifest_generation.providers.opengwas.source_metadata_adapter import NOT_STATED, write_source_metadata_table
from manifest_generation.providers.opengwas.write_acquisition_manifest import (
    default_workers,
    write_acquisition_manifest,
)
from manifest_generation.source_inventory import InventoryError

CONFIG = GENERATOR_DIR / "release-legacy-eur-hybrid.yaml"
RAW_ROOT = Path("/data/opengwasdb/raw")
#: Below this many rows ``lacks`` notes a file that no source designates not imputed: a note, not a
#: hold, since only a targeted array or a published subset is sparse (ADR 0046 §3).
SPARSE_ROWS = 1_000_000
#: The file in an origin that names the Source Collection it was prepared for.
ORIGIN_COLLECTION = "source-collection"
DEFAULT_COLLECTION = "opengwas-ieu-ab"
#: A frozen inventory's files (``inventory.freeze_release``), after its snapshot id.
INVENTORY_SUFFIXES = (".tsv", ".meta.yaml", ".acquisition-manifest.tsv", ".source-metadata.tsv")
#: The triage's terms groups the owner's ruling of 26 December 2026 named (ADR 0046 §6).
CONSORTIUM_TERMS = ("PGC", "SSGAC")
#: What the data session's triage writes for a study completion must leave alone.
TRIAGE_NOT_IMPUTED = re.compile(r"\Asparse: .*not-imputed", re.IGNORECASE)
#: A legacy ``note`` naming a targeted array, whose file covers that array's variants only.
TARGETED_ARRAY = re.compile(r"\b(?:cardio-?)?metabo-?chip\b|\bimmuno-?chip\b|\bexome[ -]?chip\b", re.IGNORECASE)


def splice_ids(snapshot: Snapshot) -> list[str]:
    return [r["analysis_id"] for r in snapshot.tables["splice-list.tsv"] if r["set"] in LEGACY_SETS and r["status"] == "in"]


def not_imputed_table(snapshot: Snapshot) -> dict[str, str]:
    """``analysis_id -> reason`` for each legacy study whose file is sparse (ADR 0046 §3).

    Only a targeted array or a published subset is sparse: a study the splice list marks
    ``not_imputed``, one the triage tells completion to leave alone, or one whose legacy ``note``
    names a targeted array (Metabochip). The legacy ``imputation_panel`` ``not imputed`` describes
    the study's genotypes, not its file, and a low row count alone designates nothing.
    """
    taken = set(splice_ids(snapshot))
    splice = {r["analysis_id"]: r for r in snapshot.tables["splice-list.tsv"]}
    legacy = {r["id"]: r for r in snapshot.tables["ieu-ab-legacy-metadata.tsv"]}
    triage = {r["id"]: r for r in snapshot.tables["ieu-ab-triage.tsv"]}
    table: dict[str, str] = {}
    for analysis_id in sorted(taken):
        why: list[str] = []
        if splice[analysis_id].get("not_imputed") == "yes":
            why.append("marked not imputed on the splice list")
        reason = triage.get(analysis_id, {}).get("reason", "")
        if TRIAGE_NOT_IMPUTED.match(reason):
            why.append(f"the triage says '{reason}'")
        note = legacy.get(analysis_id, {}).get("note", "")
        if TARGETED_ARRAY.search(note):
            why.append(f"a targeted array (legacy note '{note}')")
        if why:
            table[analysis_id] = (f"a sparse legacy source: {'; '.join(why)} (#647, inputs taken "
                                  f"{snapshot.taken_on}), so completion leaves it Observed-Only (ADR 0046 §3)")
    return table


def consortium_terms_table(snapshot: Snapshot) -> list[dict[str, str]]:
    taken = set(splice_ids(snapshot))
    return [
        {"analysis_id": r["id"], "terms_group": r["terms_group"], "consortium": r["consortium"]}
        for r in sorted(snapshot.tables["ieu-ab-triage.tsv"], key=lambda r: r["id"])
        if r["id"] in taken and r["terms_group"] in CONSORTIUM_TERMS
    ]


def write_derived_tables(snapshot: Snapshot) -> None:
    """``not-imputed.json`` and ``pgc-ssgac.tsv``, beside the copies they are derived from."""
    (snapshot.directory / "not-imputed.json").write_text(
        json.dumps(not_imputed_table(snapshot), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with (snapshot.directory / "pgc-ssgac.tsv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, ["analysis_id", "terms_group", "consortium"], delimiter="\t",
                                lineterminator="\n")
        writer.writeheader()
        writer.writerows(consortium_terms_table(snapshot))


def source_collection_id(config: Path = CONFIG) -> str:
    """The Source Collection a release config is for."""
    document = yaml.safe_load(Path(config).read_text(encoding="utf-8"))
    return str(document["source_collection"]["source_collection_id"])


def current_inputs(config: Path = CONFIG) -> Path:
    """The inputs copy the release config reads: the directory of its effect-scale screen."""
    document = yaml.safe_load(Path(config).read_text(encoding="utf-8"))
    screen = Path(document["release_policy"]["effect_scale_screen"])
    return (screen if screen.is_absolute() else REPO_ROOT / screen).parent


def pointed(text: str, *, snapshot: str, table: Path, manifest: Path, inputs: Path) -> str:
    """The release config's text pointed at a snapshot, its connectors and its inputs, nothing else changed."""
    relative = legacy_inputs.repository_path(inputs)
    replacements = (
        (r"(\n    snapshot_id: ).*", rf"\g<1>{snapshot}"),
        (r"(\n    source_metadata_table: ).*", rf"\g<1>{table}"),
        (r"(\n    acquisition_manifest: ).*", rf"\g<1>{manifest}"),
        (r"(\n  effect_scale_screen: ).*", rf"\g<1>{relative}/effect-scale-screen.tsv"),
        (r"(\n  not_imputed: ).*", rf"\g<1>{relative}/not-imputed.json"),
    )
    for pattern, replacement in replacements:
        text, found = re.subn(pattern, replacement, text, count=1)
        if found != 1:
            raise LegacyInputError(f"cannot find the release config line {pattern!r} to point at the new set")
    return text


def _superpopulation(config: Path) -> str | None:
    """The ancestry a release config selects."""
    policy = (yaml.safe_load(Path(config).read_text(encoding="utf-8")) or {}).get("release_policy") or {}
    return policy.get("selection_superpopulation")


def _digest(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def refresh(origin: Path, *, config: Path = CONFIG, inputs_root: Path | None = None,
            connectors_root: Path | None = None, hash_cache: Path | None = None,
            workers: int = 32, repo_root: Path = REPO_ROOT, screen: Path | None = None) -> dict[str, Any]:
    """Refresh the inputs copy, the connectors and the frozen inventory together (module docstring).

    The hash cache, every file the lineage checks hash by path, size and modification time, is
    ``sha256-cache.tsv`` among the connectors unless `hash_cache` names another.
    """
    from manifest_generation.inventory import freeze_release
    from manifest_generation.release_config import load_release_config

    config = Path(config)
    collection = source_collection_id(config)
    _require_own_origin(Path(origin), config, collection)
    inputs_root = inputs_root or config.parent / "inputs"
    _require_own_folder(config)
    connectors_root = connectors_root or RAW_ROOT / collection / "connectors"
    hash_cache = hash_cache or connectors_root / "sha256-cache.tsv"
    inputs_root.mkdir(parents=True, exist_ok=True)
    connectors_root.mkdir(parents=True, exist_ok=True)
    stage = inputs_root / f".staging-{os.getpid()}"
    shutil.rmtree(stage, ignore_errors=True)
    staged_config = config.with_name(f".{config.name}.staging-{os.getpid()}")
    connectors_stage = connectors_root / f".staging-{os.getpid()}"
    try:
        legacy_inputs.take_snapshot(origin, stage,
                                    sources={"effect-scale-screen.tsv": screen} if screen is not None else None)
        record = load_snapshot(stage).record
        inputs_key = _digest(*(f"{name} {facts['sha256']}" for name, facts in sorted(record["files"].items())))[:12]
        inputs = inputs_root / inputs_key
        if inputs.is_dir():
            shutil.rmtree(stage)  # the same copies, already there
        else:
            stage.rename(inputs)
        snapshot = load_snapshot(inputs)
        write_derived_tables(snapshot)

        shutil.rmtree(connectors_stage, ignore_errors=True)
        connectors_stage.mkdir()
        table = connectors_stage / f"{collection}.source-metadata.tsv"
        manifest = connectors_stage / f"{collection}.acquisition-manifest.tsv"
        derived = write_source_metadata_table(snapshot, table)
        ids = [row["source_analysis_id"] for row in derived.rows]
        acquired, _ = write_acquisition_manifest(snapshot, ids, manifest, workers=workers, hash_cache=hash_cache)
        snapshot_id = (f"{collection}-"
                       f"{_digest(inputs_key, legacy_inputs.sha256_file(table), legacy_inputs.sha256_file(manifest))[:12]}")
        connectors = connectors_root / snapshot_id
        if connectors.is_dir():
            shutil.rmtree(connectors_stage)  # the same connectors, already written
        else:
            connectors_stage.rename(connectors)
        table, manifest = connectors / table.name, connectors / manifest.name

        old_text = config.read_text(encoding="utf-8")
        new_text = pointed(old_text, snapshot=snapshot_id, table=table, manifest=manifest, inputs=inputs)
        changed = new_text != old_text
        staged_config.write_text(new_text, encoding="utf-8")
        outcome = freeze_release(load_release_config(staged_config, repo_root))
        os.replace(staged_config, config)  # the switch: before it, nothing the config names changed
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        shutil.rmtree(connectors_stage, ignore_errors=True)
        staged_config.unlink(missing_ok=True)
    removed = _remove_unnamed(inputs_root, inputs, outcome.inventory_path.parent, collection, snapshot_id)
    not_ready = {a.analysis_id: a.row["error"] for a in acquired if a.row["status"] != "ok"}
    return {"snapshot_id": snapshot_id, "changed": changed, "inputs": inputs, "table": table,
            "manifest": manifest, "inventory": outcome.inventory_path, "rows": len(ids),
            "not_ready": not_ready, "missing": {k: len(v) for k, v in derived.missing.items()},
            "removed": removed}


def _require_own_origin(origin: Path, config: Path, collection: str) -> None:
    """Refuse an origin prepared for another collection: every one accepts any ``ieu`` or ``bbj`` study.

    An origin names its collection in ``source-collection`` (one line). The European one, older
    than that file, need not: it is the only collection whose origin may leave it out.
    """
    path = origin / ORIGIN_COLLECTION
    named = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    if named != collection and (named or collection != DEFAULT_COLLECTION):
        raise LegacyInputError(f"{origin} names {named or 'no Source Collection'} in {ORIGIN_COLLECTION}, and {config} is "
                               f"{collection}'s")


def _require_own_folder(config: Path) -> None:
    """Refuse a config that shares its folder, and so its ``inputs/`` and reviewed tables, with another."""
    for other in sorted(config.parent.glob("*.yaml")):
        if other.resolve() == config.resolve() or other.name.startswith("."):
            continue
        document = yaml.safe_load(other.read_text(encoding="utf-8"))
        if isinstance(document, dict) and "source_collection" in document:
            raise LegacyInputError(f"{config} and {other} are two release configs in one folder, and each refresh removes "
                                   "the inputs its own no longer names: give each a folder")


def _remove_unnamed(inputs_root: Path, inputs: Path, inventories: Path, collection: str, snapshot_id: str) -> list[str]:
    """The inputs copies and frozen inventories of this collection the release config no longer names."""
    removed: list[str] = []
    for directory in inputs_root.iterdir():
        if directory.is_dir() and directory != inputs and not directory.name.startswith("."):
            shutil.rmtree(directory)
            removed.append(str(directory))
    # The digest is matched whole: one collection's id can begin another's.
    own = re.compile(rf"{re.escape(collection)}-[0-9a-f]{{12}}(?:{'|'.join(map(re.escape, INVENTORY_SUFFIXES))})")
    for path in inventories.glob(f"{collection}-*"):
        if own.fullmatch(path.name) and not path.name.startswith(f"{snapshot_id}."):
            path.unlink()
            removed.append(str(path))
    return removed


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
        read_imputation_score_declarations,
        source_keyed_policy,
        source_label_rule,
        trait_sources,
    )
    from manifest_generation.generate_candidate import admitted_ids, published_sources
    from manifest_generation.source_inventory import read_inventory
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
    label_rule = source_label_rule(config)
    standing = admitted_ids(store_id, registry_root)
    screen = {}
    if base.effect_scale_screen_path is not None:
        with base.effect_scale_screen_path.open(encoding="utf-8") as handle:
            screen = {r["analysis_id"]: r for r in csv.DictReader(handle, delimiter="\t")}
    derivations = _derivations(base.inventory_provenance_path)
    mapped = map_trait_ontologies(trait_sources(metadata), load_canonical_trait_mapping_table(
        base.canonical_trait_mapping_table)).mappings
    # The resolver manifest's refusals, as an Increment's prepare stage finds them: one call over
    # every ready row. The reviewed tables are checked against the whole inventory once, here; a
    # study that stops the whole call (a p-value test its label needs) is then held and set aside,
    # and the others are diagnosed without it (#647 review).
    source_keyed_policy(ready, config, metadata)
    refusals: dict[str, str] = {}
    remaining = list(ready)
    while remaining:
        try:
            manifest = derive_resolver_manifest(remaining, config, metadata, adds_to_store=True, published=published,
                                                refuse_unknown=False)
        except CandidateError as exc:
            named = next((row for row in remaining if str(exc).startswith(f"{row.analysis_id}:")), None)
            if named is None:
                raise
            refusals[named.analysis_id] = _short(str(exc), named.analysis_id)
            remaining.remove(named)
            continue
        refusals.update({entry.analysis_id: _short(entry.refusal, entry.analysis_id) for entry in manifest if entry.refusal})
        break
    scored = read_imputation_score_declarations(config.imputation_score_declarations, [row.analysis_id for row in rows])
    report: list[dict[str, str]] = []
    for row in rows:
        holds: list[str] = []
        notes: list[str] = []
        resolved = metadata.get(row.analysis_id)
        if not row.ready:
            holds.append(f"a usable file ({row.readiness_status}: {row.error})")
        else:
            if row.analysis_id not in scored and "info" in _header(Path(row.data_file)):
                holds.append("an imputation score declaration (release_policy.imputation_score_declarations): its file "
                             "has an `info` column, and without one the INFO floor reads none")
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
            disagreeing = (label_rule.disagreement(resolved)
                           if label_rule is not None and resolved is not None and row.analysis_id not in standing
                           else "")
            admission = config.ancestry_admissions.get(row.analysis_id)
            if (disagreeing and row.analysis_id not in config.reviewed_exclusions
                    and (admission is None or admission.source_sha256 != row.sha256)):
                holds.append(f"an ancestry admission for its file (release_policy.ancestry_admissions, ADR 0046 §5): "
                             f"its source label {disagreeing}, so it is excluded as ancestry_label_unreviewed "
                             "on its fit alone")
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
            if resolved is not None and resolved.original_effect_scale == NOT_STATED:
                notes.append("its source states no unit for its effects: original_effect_scale is "
                             f"'{NOT_STATED}', and the stored scale is "
                             + ("its effect_scale_decisions row's" if decision is not None else "its study design's method tier's"))
            if resolved is not None and row.analysis_id not in config.sample_size_overrides \
                    and not (decision is not None and decision.counts):
                counted = [_whole(resolved.n_cases), _whole(resolved.n_controls), _whole(resolved.sample_size)]
                if None not in counted and counted[0] + counted[1] != counted[2]:
                    notes.append(f"its cases and controls add to {counted[0] + counted[1]}, not its recorded total "
                                 f"{counted[2]}: listed for the data session, not settled by a rule (#647)")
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


def _header(path: Path) -> list[str]:
    """The column names of a GWAS-SSF file, or none where it is not on this host."""
    if not path.is_file():
        return []
    with (gzip.open if path.suffix == ".gz" else open)(path, "rt", encoding="utf-8") as handle:
        return handle.readline().rstrip("\r\n").split("\t")


def _whole(cell: str | None) -> int | None:
    try:
        number = float(cell or "")
    except ValueError:
        return None
    return int(number) if number > 0 and number == int(number) else None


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
    fresh = commands.add_parser("refresh", help="refresh the inputs copy, connectors and inventory together")
    fresh.add_argument("--from", dest="origin", type=Path,
                       help=f"the curated tables; default, for {CONFIG.name} only: {DEFAULT_ORIGIN}")
    fresh.add_argument("--config", type=Path, default=CONFIG)
    fresh.add_argument("--connectors", type=Path, help="default: /data/opengwasdb/raw/<collection id>/connectors")
    fresh.add_argument("--hash-cache", type=Path, help="default: sha256-cache.tsv among the connectors")
    fresh.add_argument("--workers", type=int, default=default_workers())
    fresh.add_argument("--screen", type=Path,
                       help="the effect-scale screen to take, in place of the one under --from "
                            "(one the data session has not placed yet); the snapshot records where it came from")
    place = commands.add_parser("place-reviewed", help="check and place the reviewed rows")
    place.add_argument("--from", dest="origins", type=Path, action="append", required=True,
                       help="a folder of reviewed tables; repeat it, a later folder's row replacing an earlier one's")
    place.add_argument("--config", type=Path, default=CONFIG, help="the release config to name the tables in")
    report = commands.add_parser("lacks", help="name every study that lacks something the registry needs")
    report.add_argument("--config", type=Path, default=CONFIG)
    report.add_argument("--store-id", help=f"default, for {CONFIG.name} only: OGS-00011")
    report.add_argument("--registry-root", type=Path, default=REPO_ROOT / "stores")
    report.add_argument("--out-dir", type=Path, required=True)
    tables = commands.add_parser(
        "splice-tables", help="derive the splice's roster, re-admissions and replacements (splice_tables)")
    tables.add_argument("--out", type=Path, required=True, help="the folder to write the three tables into")
    tables.add_argument("--config", type=Path, required=True,
                        help="the bundle's release config, whose reviewed decisions, floors and exclusions are read")
    tables.add_argument("--store-id", help="default: OGS-00011")
    tables.add_argument("--registry-root", type=Path, default=REPO_ROOT / "stores")
    tables.add_argument("--repo-root", type=Path)
    tables.add_argument("--splice-list", type=Path, help="default: the current inputs snapshot's, checked")
    tables.add_argument("--acquisition-manifest", type=Path,
                        help="the Catalog Acquisition Manifest step 2 wrote: each replacement's file checksum")
    tables.add_argument("--resolved", type=Path,
                        help="the rendered Increment's analyses.tsv: `repaired` read off the resolved rows")
    tables.add_argument("--only", type=Path, metavar="ROSTER",
                        help="a narrowed run's roster (an analysis_id column): derive from the full inputs and "
                             "keep only these studies; with --resolved, only they need resolved rows")
    args = parser.parse_args(argv)
    # OGS-00011's folder, Store and snapshot are the defaults of its own collection only.
    if args.command in ("refresh", "lacks") and args.config.resolve() != CONFIG.resolve():
        option, given = ("--from", args.origin) if args.command == "refresh" else ("--store-id", args.store_id)
        if given is None:
            parser.error(f"{args.command} needs {option} for a collection other than {source_collection_id()}")
    if args.command == "refresh":
        args.origin = args.origin or DEFAULT_ORIGIN
    if args.command in ("lacks", "splice-tables"):
        if args.command == "splice-tables" and (
                args.store_id not in (None, "OGS-00011") or _superpopulation(args.config) != _superpopulation(CONFIG)
        ) and None in (args.store_id, args.splice_list):
            parser.error("splice-tables is OGS-00011's, with its snapshot, by default: name --store-id and --splice-list "
                         "for another Store")
        args.store_id = args.store_id or "OGS-00011"
    if args.command == "splice-tables":
        from manifest_generation.providers.opengwas import splice_tables

        try:
            return splice_tables.main(args)
        except (splice_tables.SpliceTablesError, InventoryError, LegacyInputError, OSError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    try:
        if args.command == "refresh":
            written = refresh(args.origin, config=args.config, connectors_root=args.connectors,
                              hash_cache=args.hash_cache, workers=args.workers, screen=args.screen)
            print(yaml.safe_dump({k: str(v) if isinstance(v, Path) else v for k, v in written.items()},
                                 sort_keys=False))
        elif args.command == "place-reviewed":
            snapshot = load_snapshot(current_inputs(args.config))
            record = legacy_inputs.place_reviewed_rows(
                args.origins, args.config.parent, splice_ids(snapshot),
                screen=snapshot.tables["effect-scale-screen.tsv"], config=args.config,
                screen_origin=snapshot.record["files"]["effect-scale-screen.tsv"]["origin"])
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
