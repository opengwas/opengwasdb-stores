#!/usr/bin/env python3
"""Derive OGS-00011's reviewed effect-scale, hits and exclusion tables from the owner's review (#643).

The EUR Hybrid's release config names three reviewed tables (ADR 0046 §9):

- ``release_policy.effect_scale_decisions`` (``effect-scale-decisions.tsv``): each
  published Analysis whose scale the owner corrected, with the scale it is built on, the
  source repair that puts its file there, its case and control counts, and the source and
  reason. It is also what ``effect-scale-screen --decisions`` reads.
- ``release_policy.hits_decisions`` (``hits-decisions.tsv``): each published Analysis
  whose Top Hits by beta/SE and by P disagree, and which the owner kept.
- ``release_policy.reviewed_exclusions`` (``reviewed-exclusions.tsv``): each published
  Analysis the owner ordered out: the paper review's ``remove`` and ``remove_until_settled``,
  and every included Analysis declared ``joint_2df`` (owner's decision, 27 December 2026).

Both are derived, never typed, from ``effect-scale-review/`` so that a rebuild from source
gives what ``opengwasdb rescale-effects`` gave the published Store:

- every row of ``rescale-ogs-00011.tsv``: ``undo_sd`` is log odds from the original source
  (no repair), ``linear_0_1`` is log odds from the ``linear_0_1`` repaired copy. A blank
  count is the published row's, as ``rescale-effects`` reads it;
- every ``rebuild:<repair>`` of ``published.tsv``: its true scale, through its repair;
- every row of ``sd-labelled.tsv`` (the owner's 26 December review of the 187 labelled ``sd``)
  that neither of those decides: a rebuild from source the issue names, in
  :data:`REBUILT_FROM_SOURCE`, with its reviewed scale and counts. Any other is refused;
- a hits decision for every published Analysis whose disposition was a hits disagreement
  and which the owner kept, rescaled, or rebuilt from single-cohort SEs with the residual
  false hits accepted for the erratum. A rebuild from SEs derived from P is expected to
  agree, so it gets none: if it still disagrees, it is held.

An Analysis is decided by one source only, and an excluded one has no scale or hits decision.

Splice candidates are not derived: their counts come from prevalences, and some are log
hazards, which the release has no method tier for. Their rows are the #640 run's to write.

    pixi run python3 -m manifest_generation.providers.gwas_catalog.derive_effect_scale_decisions

``--check`` writes nothing and exits 1 when the committed tables differ from the derivation.
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
from pathlib import Path

from manifest_generation.p_value_tests import (
    EFFECT_SCALE_DECISION_COLUMNS,
    HITS_DECISION_COLUMNS,
    REVIEWED_EXCLUSION_COLUMNS,
)

GENERATOR = Path("resources/generators/gwas-catalog-eur-hybrid")
REVIEW = GENERATOR / "effect-scale-review"
BUNDLE = Path("stores/OGS-00011/analyses.tsv")
DECISIONS = GENERATOR / "effect-scale-decisions.tsv"
HITS = GENERATOR / "hits-decisions.tsv"
EXCLUSIONS = GENERATOR / "reviewed-exclusions.tsv"
P_VALUE_TESTS = GENERATOR / "p-value-tests.tsv"
#: The reviewed rows the in-place rescale cannot correct, rebuilt from source instead (#643, the
#: owner's review of 26 December 2026): why each needs it.
REBUILT_FROM_SOURCE = {
    "GCST90295971": "rebuild from the same source: its rescaled SE is too large to store in place",
    "GCST90827693": "rebuild from the same source: its rescaled SE is too large to store in place",
    "GCST90292553": "rebuild from its per_genotype_sd copy: its effects are per SD of genotype",
}
#: The removals of the paper review, and the joint tests: what the owner ordered out of the Store.
REMOVALS = ("remove", "remove_until_settled")
JOINT_TESTS = "joint_2df"
JOINT_SOURCE = "owner's decision, 27 December 2026 (#643): every Analysis declared joint_2df leaves the Store"
#: The review's ``true_scale`` -> the Stored Effect Scale it is built on. Standardised effects
#: are SD units; an effect written as ``z/sqrt(2pq Neff)`` is half a log odds, doubled by its repair.
SCALES = {"sd": "sd", "standardised": "sd", "log_or": "log_or"}
NEFF_SCALE = "log_or"
#: Rebuilds after which a residual hits disagreement is the owner's accepted erratum (27 Dec 2026).
HITS_ACCEPTED_REBUILDS = ("se_from_p_single_cohort",)
REVIEWED = "owner review, 27 December 2026 (#643)"


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def _clean(text: str) -> str:
    return " ".join(text.replace("\t", " ").split())


def derive(root: Path) -> tuple[str, str, str]:
    """The three tables' text, from the review files and the published ``analyses.tsv``."""
    published = {row["analysis_id"]: row for row in _read(root / BUNDLE)}
    review = _read(root / REVIEW / "published.tsv")
    decisions: dict[str, dict[str, str]] = {}
    for row in _read(root / REVIEW / "rescale-ogs-00011.tsv"):
        held = published[row["analysis_id"]]
        cases, controls = row["n_cases"] or held["n_cases"], row["n_controls"] or held["n_controls"]
        if not (cases and controls):
            raise ValueError(f"{row['analysis_id']}: no counts in the rescale table or the published row")
        decisions[row["analysis_id"]] = {
            "scale": row["stored_effect_scale"],
            "repair": "" if row["basis"] == "undo_sd" else row["basis"],
            "n_cases": cases, "n_controls": controls,
            "source": row["source"], "reason": f"rescale {row['basis']}: {row['reason']}",
        }
    hits: dict[str, dict[str, str]] = {}
    for row in review:
        analysis_id, decision = row["analysis_id"], row["owner_decision"].split(" ")[0]
        kind, _, repair = decision.partition(":")
        source = f"PMID {row['pmid']}; {REVIEWED}"
        if kind == "rebuild":
            if analysis_id in decisions:
                raise ValueError(f"{analysis_id}: rebuilt by the paper review and rescaled in place")
            scale = NEFF_SCALE if repair == "neff_z_to_log_or" else SCALES[row["true_scale"]]
            counts = (row["n_cases"], row["n_controls"]) if row["n_cases"] and row["n_controls"] else ("", "")
            decisions[analysis_id] = {
                "scale": scale, "repair": repair, "n_cases": counts[0], "n_controls": counts[1],
                "source": source, "reason": _clean(f"{decision}: {row['model']}"),
            }
        elif kind == "rescale" and analysis_id not in decisions:
            raise ValueError(f"{analysis_id}: the owner approved its rescale, but rescale-ogs-00011.tsv lacks it")
        if "hits" in row["old_disposition"] and (
            kind in ("keep", "rescale") or (kind == "rebuild" and repair in HITS_ACCEPTED_REBUILDS)
        ):
            hits[analysis_id] = {
                "source": source, "reason": _clean(f"{row['owner_decision']}: {row['reason'] or row['model']}"),
            }
    for row in _read(root / REVIEW / "sd-labelled.tsv"):
        analysis_id = row["analysis_id"]
        if analysis_id in decisions or any(r["analysis_id"] == analysis_id for r in review):
            continue
        if analysis_id not in REBUILT_FROM_SOURCE:
            raise ValueError(f"{analysis_id}: reviewed in sd-labelled.tsv, but neither rescaled nor rebuilt")
        decisions[analysis_id] = {
            "scale": row["scale"], "repair": "" if row["basis"] == "undo_sd" else row["basis"],
            "n_cases": row["n_cases"], "n_controls": row["n_controls"],
            "source": f"PMID {row['pmid']}; owner review, 26 December 2026 (#643)",
            "reason": _clean(f"{REBUILT_FROM_SOURCE[analysis_id]}; {row['model']}; counts {row['counts']}"),
        }
    unused = sorted(set(REBUILT_FROM_SOURCE) - set(decisions))
    if unused:
        raise ValueError(f"{', '.join(unused)}: named as rebuilt from source, but not in sd-labelled.tsv")
    exclusions: dict[str, dict[str, str]] = {}
    for row in review:
        if row["owner_decision"].split(" ")[0] in REMOVALS:
            exclusions[row["analysis_id"]] = {
                "source": f"PMID {row['pmid']}; {REVIEWED}",
                "reason": _clean(f"{row['owner_decision']}: {row['reason'] or row['model']}"),
            }
    for row in _read(root / P_VALUE_TESTS):
        held = published.get(row["analysis_id"])
        if row["p_value_test"] == JOINT_TESTS and held is not None and held["exclude_from_build"] != "true":
            exclusions[row["analysis_id"]] = {"source": JOINT_SOURCE, "reason": _clean(f"joint_2df: {row['reason']}")}
    both = sorted(set(exclusions) & (set(decisions) | set(hits)))
    if both:
        raise ValueError(f"{', '.join(both)}: excluded, and decided in another table too")
    return (_render(EFFECT_SCALE_DECISION_COLUMNS, decisions), _render(HITS_DECISION_COLUMNS, hits),
            _render(REVIEWED_EXCLUSION_COLUMNS, exclusions))


def _render(columns: tuple[str, ...], rows: dict[str, dict[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_NONE, escapechar=None)
    writer.writerow(columns)
    for analysis_id in sorted(rows):
        writer.writerow([analysis_id, *(rows[analysis_id][column] for column in columns[1:])])
    return out.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--check", action="store_true", help="compare with the committed tables")
    args = parser.parse_args(argv)
    texts = dict(zip((DECISIONS, HITS, EXCLUSIONS), derive(args.repo_root)))
    if args.check:
        stale = [str(path) for path, text in texts.items()
                 if not (args.repo_root / path).is_file() or (args.repo_root / path).read_text(encoding="utf-8") != text]
        if stale:
            print(f"stale: {', '.join(stale)}; re-run without --check", file=sys.stderr)
            return 1
        return 0
    for path, text in texts.items():
        (args.repo_root / path).write_text(text, encoding="utf-8")
        print(f"{path}: {text.count(chr(10)) - 1} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
