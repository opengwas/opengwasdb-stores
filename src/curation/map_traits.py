#!/usr/bin/env python3
"""Look for an ontology term for every trait label of a new release that its source gives none.

    pixi run -e curation map-traits --config <release config>

Run once the Source Inventory is frozen. It reads the frozen Source Metadata
Table, takes each phenotype label with no source ontology term that the
Canonical Trait Mapping Table does not answer and no earlier run assessed, and
runs one curation round (``curation.round``) over them. Then, in the Reference
Resource directory:

- ``mapping.tsv`` gains each label whose term clears the confidence gates;
- ``assessed.tsv`` gains every other label, with what the round found;
- ``review-queue-<round>.tsv`` holds the uncertain ones for a curator.

Review the diff and commit it. ``generate-candidate`` then reads the table
offline, and refuses a release with a phenotype label that is in neither file,
so every new Store goes through here. An Analysis with a term of its source's own
is never looked for.

The release, index, vectors, embedding model and chooser are pinned in the
resource's ``resource.yaml`` under ``assessment``. Labels are embedded in this
process; the one thing that leaves the host is each label with its shortlist of
ontology terms, to the chooser. With nothing to assess, nothing is read or sent.

A stopped run resumes wherever it stopped: ``<snapshot>-<table>.pending`` names its
round directory until the run ends, and each answer already paid for is kept there.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import yaml

from curation import gap_scan, promotion
from curation import round as round_mod
from curation.chooser import NONE_SUITABLE, ChoiceError, Chooser
from curation.embedding import Embedder, EmbeddingError, LocalModelEmbedder
from curation.ontology import IndexFormatError
from manifest_generation import REPO_ROOT
from manifest_generation.connector_tsv import FreezeError, read_connector
from manifest_generation.freeze import frozen_paths
from manifest_generation.source_inventory import sha256_file
from manifest_generation.source_metadata_table import SOURCE_METADATA_TABLE
from manifest_generation.trait_ontology_mapping import (
    ASSESSED_FILENAME,
    ASSESSED_OUTCOMES,
    CANONICAL_TRAIT_MAPPING_RESOURCE,
    TraitOntologyMappingError,
    load_canonical_trait_mapping_table,
    source_trait,
    unassessed_labels,
)
from ogstores import record_files

ASSESSED_COLUMNS: tuple[str, ...] = (
    "trait_label", "outcome", "best_ontology_id", "best_ontology_label", "confidence",
    "ontology_release", "chooser_id", "round_id", "assessed_at",
)
#: What ``assessed.tsv`` says of a label the round did not map.
REVIEW, NO_SUITABLE_TERM, NO_CANDIDATE = ASSESSED_OUTCOMES

DEFAULT_MAX_COST_USD: float = 5.0
DEFAULT_WORKERS: int = 24
#: The labels a round asks about, in its directory.
QUEUE_FILENAME = "labels.tsv"
#: Candidates a committed review queue keeps for each label, most probable first.
REVIEW_CANDIDATES: int = 10


class MapTraitsError(ValueError):
    """The release's labels cannot be assessed."""


@dataclass(frozen=True)
class Outcome:
    round_dir: Path | None
    assessed: int
    mapped: int
    review: int
    no_suitable: int
    no_candidate: int
    cost_usd: float


def _yaml(path: Path) -> Mapping[str, Any]:
    try:
        document = yaml.safe_load(record_files.read_text(path))
    except (OSError, yaml.YAMLError) as exc:
        raise MapTraitsError(f"cannot read {path}: {exc}") from exc
    if not isinstance(document, Mapping):
        raise MapTraitsError(f"{path} is not a mapping")
    return document


def release_inputs(config_path: Path, repo_root: Path = REPO_ROOT) -> tuple[Path, Path]:
    """The frozen inventory's provenance and the mapping table's directory a release config names.

    The config is checked in full by ``generate-candidate``; this environment
    has no ``opengwasdb``, so it reads only where these two are.
    """
    config = _yaml(config_path)
    try:
        inventory = config["source_collection"]["inventory"]
        provenance = frozen_paths(repo_root / inventory["directory"], inventory["snapshot_id"]).provenance
        wanted = config["trait_ontology_mapping"]["reference_resource_id"]
        table = next(r["location"] for r in config["reference_resources"] if r["resource_id"] == wanted)
    except (KeyError, TypeError, StopIteration) as exc:
        raise MapTraitsError(f"{config_path} names no frozen inventory or no trait mapping table") from exc
    return provenance, repo_root / table


def labels_to_assess(provenance_path: Path, resource_dir: Path) -> dict[str, list[str]]:
    """Each label the release would leave unmapped and nobody has assessed, with its Analyses."""
    # The freeze validated this table, and generation does again. Here only its
    # bytes are checked, because the full check needs ``opengwasdb``.
    if not record_files.stored(provenance_path).is_file():
        raise MapTraitsError(f"{provenance_path} not found: freeze the Source Inventory first")
    try:
        frozen = _yaml(provenance_path)["source_metadata_table"]["frozen"]
        path, sha256 = provenance_path.parent / frozen["path"], frozen["sha256"]
    except (KeyError, TypeError) as exc:
        raise MapTraitsError(f"{provenance_path} records no frozen Source Metadata Table") from exc
    _, rows = read_connector(path, SOURCE_METADATA_TABLE)
    if record_files.sha256(path) != sha256:
        raise MapTraitsError(f"{path} was edited after the freeze")
    sources = [source_trait(row["source_analysis_id"], row) for _, row in rows]
    return unassessed_labels(sources, load_canonical_trait_mapping_table(resource_dir))


def _pins(resource_dir: Path) -> Mapping[str, Any]:
    pins = _yaml(resource_dir / promotion.RESOURCE_YAML_FILENAME).get("assessment")
    wanted = {"index", "embeddings", "embeddings_build_id", "model", "model_sha256", "chooser", "chooser_model"}
    if not isinstance(pins, Mapping) or set(pins) != wanted:
        raise MapTraitsError(f"{resource_dir}/resource.yaml must pin assessment: {', '.join(sorted(wanted))}")
    return pins


def model_sha256(model_dir: Path) -> str:
    """One digest of every file of the embedding model: other weights would not match the stored vectors."""
    digest = hashlib.sha256()
    for path in sorted(p for p in model_dir.rglob("*") if p.is_file()):
        digest.update(f"{path.relative_to(model_dir)} {sha256_file(path)}\n".encode())
    return digest.hexdigest()


def _embed_with_model(round_dir: Path, model_dir: str, model_id: str) -> None:
    round_mod.run_embed_traits(round_dir, embedder=LocalModelEmbedder(model_dir, model_id))


def _embed_in_a_process(round_dir: Path, pins: Mapping[str, Any], model_id: str) -> None:
    """Embed in a process of its own: torch's threads must not be running when the search forks."""
    if model_sha256(Path(pins["model"])) != pins["model_sha256"]:
        raise MapTraitsError(f"{pins['model']} is not the pinned model")
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        pool.submit(_embed_with_model, round_dir, pins["model"], model_id).result()


def _round_name(snapshot: str, labels: Iterable[str], pins: Mapping[str, Any], resource_dir: Path) -> str:
    asked = json.dumps([str(Path(resource_dir).resolve()), sorted(map(gap_scan.normalize_trait_label, labels)), dict(pins)], sort_keys=True)
    return f"{snapshot}-{hashlib.sha256(asked.encode()).hexdigest()[:8]}"


def _unfinished_round(
    pending: Path, snapshot: str, queue: Iterable[str], pins: Mapping[str, Any], resource_dir: Path,
) -> Path | None:
    """The round an earlier run stopped in, if it asks this question of these labels and perhaps more.

    More, because a run that stopped after it wrote the mapping table leaves
    fewer labels to assess than its round answered.
    """
    if not pending.is_file():
        return None
    round_dir = pending.parent / pending.read_text(encoding="utf-8").strip()
    if not (round_dir / QUEUE_FILENAME).is_file():
        return None
    labels = [entry.trait_label for entry in round_mod._queue_entries_from_tsv(round_dir / QUEUE_FILENAME)]
    asked = set(map(gap_scan.normalize_trait_label, labels))
    if round_dir.name != _round_name(snapshot, labels, pins, resource_dir) or not (
            asked >= set(map(gap_scan.normalize_trait_label, queue))):
        return None
    return round_dir


def _compact(entry: promotion.ReviewEntry) -> promotion.ReviewEntry:
    """The entry with its most probable candidates only: a full shortlist is 36 KB a label."""
    probabilities = entry.proposal.probabilities
    ranked = sorted(entry.candidates, key=lambda c: -probabilities.get(c.ontology_id, 0.0))[:REVIEW_CANDIDATES]
    kept = {candidate.ontology_id for candidate in ranked} | {NONE_SUITABLE}
    return replace(
        entry, candidates=tuple(ranked),
        proposal=replace(entry.proposal, probabilities={k: v for k, v in probabilities.items() if k in kept}),
    )


def _assessed_rows(
    plan: promotion.PromotionPlan, labels: Sequence[str], config: round_mod.RoundConfig, chooser: str, on: str,
) -> list[list[str]]:
    """One ``assessed.tsv`` row for each label the round left out of the mapping table."""
    def key(label: str) -> str:
        return gap_scan.normalize_trait_label(label)

    found = {key(e.proposal.trait_label): (REVIEW, e.proposal) for e in plan.queued}
    found |= {key(e.proposal.trait_label): (NO_SUITABLE_TERM, e.proposal) for e in plan.no_suitable}
    mapped = {key(row.trait_label) for row in plan.promoted}
    rows = []
    for label in sorted(labels, key=key):
        if key(label) in mapped:
            continue
        outcome, proposal = found.get(key(label), (NO_CANDIDATE, None))
        best = ["", "", ""]
        if proposal is not None:
            abstained = proposal.selected_ontology_id == NONE_SUITABLE
            best = [
                proposal.runner_up_id if abstained else proposal.selected_ontology_id,
                proposal.runner_up_label if abstained else proposal.selected_ontology_label,
                f"{proposal.confidence:.6f}",
            ]
        rows.append([key(label), outcome, *best, config.ontology_release, chooser, config.round_id, on])
    return rows


def _append_assessed(path: Path, rows: Sequence[Sequence[str]]) -> None:
    text = path.read_text(encoding="utf-8") if path.is_file() else "\t".join(ASSESSED_COLUMNS) + "\n"
    promotion._write_text_atomically(text + "".join("\t".join(row) + "\n" for row in rows), path)


def _first_failure(config: round_mod.RoundConfig) -> str:
    """One failed label's own message, to show why."""
    for path in sorted(config.choices_dir.rglob("*.error.yaml")):
        failure = _yaml(path)
        return f". The first failure, {failure.get('trait_label')!r}: {failure.get('message')}"
    return ""


def map_traits(
    provenance_path: Path,
    *,
    resource_dir: Path = REPO_ROOT / CANONICAL_TRAIT_MAPPING_RESOURCE,
    rounds_root: Path = round_mod.DEFAULT_ROUNDS_ROOT,
    chooser: Chooser | None = None,
    embedder: Embedder | None = None,
    workers: int = DEFAULT_WORKERS,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    as_of: str | None = None,
) -> Outcome:
    """Assess the frozen release's unassessed labels, and write what was found beside the table."""
    queue = labels_to_assess(provenance_path, resource_dir)
    if not queue:
        return Outcome(None, 0, 0, 0, 0, 0, 0.0)
    pins = _pins(resource_dir)
    snapshot = provenance_path.name.removesuffix(".meta.yaml")
    table = hashlib.sha256(str(Path(resource_dir).resolve()).encode()).hexdigest()[:8]
    pending = Path(rounds_root) / f"{snapshot}-{table}.pending"
    round_dir = _unfinished_round(pending, snapshot, queue, pins, resource_dir)
    if round_dir is None:
        round_dir = Path(rounds_root) / _round_name(snapshot, queue, pins, resource_dir)
        promotion._write_text_atomically(gap_scan.format_queue_tsv([
            gap_scan.QueueEntry(label, len(analyses), (snapshot,)) for label, analyses in sorted(queue.items())
        ]), round_dir / QUEUE_FILENAME)
        promotion._write_text_atomically(round_dir.name + "\n", pending)
    queue_tsv = round_dir / QUEUE_FILENAME

    config = round_mod.init_round(
        round_dir, index_path=pins["index"], ontology_embeddings=pins["embeddings"],
        chooser_id=pins["chooser"], chooser_model=pins["chooser_model"],
        chooser_version=pins["chooser_model"], queue_tsv=queue_tsv, resource_dir=resource_dir,
    ) if not (round_dir / round_mod.ROUND_YAML_FILENAME).is_file() else round_mod.read_round_config(round_dir)
    if config.ontology_embeddings is None or config.ontology_embeddings.build_id != pins["embeddings_build_id"]:
        raise MapTraitsError(f"{pins['embeddings']} is not the pinned build {pins['embeddings_build_id']}")

    # Shortlists already written are kept: a changed one would be asked, and paid for, again.
    if not config.shortlists_path.is_file():
        round_mod.run_gap_scan(round_dir)
        if embedder is None:
            _embed_in_a_process(round_dir, pins, config.ontology_embeddings.model_id)
        else:
            round_mod.run_embed_traits(round_dir, embedder=embedder)
        round_mod.run_candidates(round_dir)
    chose = round_mod.run_choose(round_dir, chooser=chooser, workers=workers, max_cost_usd=max_cost_usd)
    reduced = round_mod.run_reduce(round_dir, allow_incomplete=True)
    if not reduced.complete:
        left = reduced.reconciliation
        raise MapTraitsError(
            f"{left.pending} label(s) unanswered and {left.error} failed"
            + (f" at the ${max_cost_usd:g} cap" if chose.cost_cap_reached else "")
            + "; nothing was written. Run it again to resume"
            + _first_failure(config)
        )
    promoted = round_mod.run_promote(round_dir, as_of=as_of)
    plan = promoted.promotion.plan
    on = promotion._resolve_reviewed_at(as_of)
    rows = _assessed_rows(plan, list(queue), config, f"{pins['chooser']}:{pins['chooser_model']}", on)
    if plan.queued:
        promotion._write_text_atomically(
            promotion.format_review_queue_tsv([_compact(entry) for entry in plan.queued]),
            resource_dir / f"review-queue-{config.round_id}.tsv")
    _append_assessed(resource_dir / ASSESSED_FILENAME, rows)
    pending.unlink()
    return Outcome(
        round_dir, len(queue), len(plan.promoted), len(plan.queued), len(plan.no_suitable),
        sum(row[1] == NO_CANDIDATE for row in rows), chose.total_cost_usd)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="map-traits", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", required=True, type=Path, help="the release config, its inventory frozen")
    parser.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="requests in flight")
    parser.add_argument("--dry-run", action="store_true", help="say how many labels need assessing, and stop")
    args = parser.parse_args(argv)
    try:
        provenance, resource_dir = release_inputs(args.config)
        if args.dry_run:
            queue = labels_to_assess(provenance, resource_dir)
            print(f"map-traits: {len(queue)} label(s) to assess")
            return 0
        found = map_traits(provenance, resource_dir=resource_dir, workers=args.workers, max_cost_usd=args.max_cost_usd)
    except (MapTraitsError, FreezeError, TraitOntologyMappingError, round_mod.RoundError, ChoiceError,
            EmbeddingError, IndexFormatError, promotion.PromotionError, gap_scan.GapScanError) as exc:
        print(f"map-traits: error: {exc}", file=sys.stderr)
        return 1
    if not found.assessed:
        print("map-traits: every phenotype label has a term or has been assessed; nothing to do")
        return 0
    print(
        f"map-traits: {found.assessed} label(s) assessed for ${found.cost_usd:.2f}: {found.mapped} mapped, "
        f"{found.review} for review, {found.no_suitable} with no suitable term, {found.no_candidate} with no "
        f"candidate.\nReview and commit {resource_dir}. Round: {found.round_dir}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
