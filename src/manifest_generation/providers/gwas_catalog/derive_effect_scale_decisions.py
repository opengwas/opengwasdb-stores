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
  Analysis the owner ordered out: the ``remove`` and ``remove_until_settled`` of the paper and
  genotype-SD reviews, and the 33 joint tests of ``effect-scale-review/joint-tests.tsv``: every
  Analysis declared ``joint_2df`` that the Store admitted when the owner decided, 27 December 2026.

Both are derived, never typed, from ``effect-scale-review/`` so that a rebuild from source
gives what ``opengwasdb rescale-effects`` gave the published Store:

- every row of ``rescale-ogs-00011.tsv``: ``undo_sd`` is log odds from the original source
  (no repair), ``linear_0_1`` is log odds from the ``linear_0_1`` repaired copy. A blank
  count is the published row's, as ``rescale-effects`` reads it;
- every ``rebuild:<repair>`` of ``published.tsv``: its true scale, through its repair; ``rebuild:original``
  (MAGIC, owner's decision of 27 December 2026) through none, from the study's own beta and SE, and
  ``keep:published`` neither a decision nor a hits row;
- every row of ``sd-labelled.tsv`` (the owner's 26 December review of the 187 labelled ``sd``)
  that neither of those decides, nor a later review removes: a rebuild from source the issue
  names, in :data:`REBUILT_FROM_SOURCE`, with its reviewed scale and counts. Any other is refused;
- every published ``rebuild:<repair>`` of ``genotype-sd.tsv`` (27 December): log odds through a
  counted ``per_genotype_sd_*`` repair with the paper's counts, or the SD scale through plain
  ``per_genotype_sd``;
- the 16 published Analyses with rounded SEs (:data:`ROUNDED_SE`): their published scale, through
  ``se_from_p``, the owner's decision on #643;
- every row of ``directions.tsv``, the published Analyses whose effects are for the wrong
  allele or none, or whose file is another study's or holds only significant variants (:data:`DIRECTIONS`): a rebuild keeps the published scale, through its reversal, and a removal
  overrides any earlier scale or hits decision;
- a hits decision for every published Analysis whose disposition was a hits disagreement
  and which the owner kept, rescaled, or rebuilt from single-cohort SEs with the residual
  false hits accepted for the erratum. A rebuild from SEs derived from P is expected to
  agree, so it gets none: if it still disagrees, it is held;
- a hits decision for each rebuild whose disagreement was found once its repaired file was
  screened, and which the owner kept (:data:`HITS_FOUND_AT_RENDER`).

An Analysis is decided by one source only, and an excluded one has no scale or hits decision.
Nothing is read from the published rows this splice changes: its drops set
``exclude_from_build``, and its replacements and the rescale write the decided scale and counts,
which are what the derivation reads (the rescale table's blank counts, the rounded SEs' scale).
:func:`cross_check` holds the committed tables to every decision the other way round, and
``--totals`` prints them by table and by decision.

Splice candidates are not derived: their counts come from prevalences, and some are log hazards.
Their rows are the #640 run's, written in ``effect-scale-review/splice-candidates.tsv`` in the scale
table's own columns and carried into it as they are. None may be an Analysis the release builds.

    pixi run python3 -m manifest_generation.providers.gwas_catalog.derive_effect_scale_decisions

``--check`` writes nothing and exits 1 when the committed tables differ from the derivation.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from collections import Counter
from pathlib import Path

from ogstores import record_files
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
}
#: The published Analyses with rounded SEs, rebuilt with the published beta and Z from P,
#: SE = |beta| / z(P) (#643, "Owner's decisions"; listed in effect-scale-review/README.md).
ROUNDED_SE = (
    "GCST005327", "GCST008396", "GCST90014287", "GCST90103632", "GCST90103633", "GCST90103634",
    "GCST90103635", "GCST90244669", "GCST90704627", "GCST90704629", "GCST90704630", "GCST90704632",
    "GCST90704633", "GCST90704638", "GCST90704639", "GCST90704640",
)
ROUNDED_SE_SOURCE = "owner's decision, 27 December 2026 (#643): the published beta with Z from P"
GENOTYPE_SD_REVIEWED = "owner review, 27 December 2026 (#643, genotype-sd.tsv)"
#: The removals of the paper review, and the joint tests: what the owner ordered out of the Store.
REMOVALS = ("remove", "remove_until_settled")
JOINT_TESTS = "joint_2df"
#: The owner's 33, frozen as decided: the Analyses declared joint_2df the Store admitted then.
JOINT_REVIEW = REVIEW / "joint-tests.tsv"
JOINT_SOURCE = "owner's decision, 27 December 2026 (#643): every Analysis declared joint_2df leaves the Store"
#: Effects for the wrong allele or none, and files holding another study's data or only significant variants (#652).
DIRECTIONS = REVIEW / "directions.tsv"
#: The splice candidates' scale rows, as the #640 run wrote them (stores#647 step 2).
CANDIDATES = REVIEW / "splice-candidates.tsv"
DIRECTIONS_SOURCE = "owner's decision, 27 December 2026 (#643): effect directions, copied files and files of significant variants only (#652)"
#: The review's ``true_scale`` -> the Stored Effect Scale it is built on. Standardised effects
#: are SD units; an effect written as ``z/sqrt(2pq Neff)`` is half a log odds, doubled by its repair.
SCALES = {"sd": "sd", "standardised": "sd", "log_or": "log_or"}
NEFF_SCALE = "log_or"
#: Rebuilds after which a residual hits disagreement is the owner's accepted erratum (27 Dec 2026).
HITS_ACCEPTED_REBUILDS = ("se_from_p_single_cohort",)
#: Hits disagreements found only once a rebuilt file was screened, and kept: the paper and
#: genotype-SD reviews never saw them. Each stays in the scale table for its rebuild (#647).
HITS_FOUND_AT_RENDER = {
    "GCST90014442": {
        "source": "PMID 34278373; owner's decision, 28 December 2026 (#647)",
        "reason": "keep: the 2,327 hits by beta/SE only are HLA variants (chr6 29.7-33.0 Mb, GRCh38) whose P was too "
                  "small to store: the file writes p_value 1 and -log10p Inf. beta/SE equals the file's own T "
                  "everywhere else, and no hit by P is missed",
    },
}
#: ``rebuild:original``: rebuilt from the original source with the study's own beta and SE, no repair.
#: The owner withdrew MAGIC's SE-from-P repair on 27 December 2026 (#643): GCST90002232 and 244 keep
#: their beta and SE and rise from 0.5% to a 1% observed floor (``maf-threshold-overrides.tsv``).
ORIGINAL = "original"
#: ``keep:published``: MAGIC's GCST90002227 and 238, which the live Store already holds on the study's own
#: beta and SE at their reviewed 4% and 2.5% floors (opengwasdb#371), stricter than 1%: nothing to
#: replace. Their published records carry no Top Hits counts, so they need no hits decision either.
KEPT_AS_PUBLISHED = "keep:published"
REVIEWED = "owner review, 27 December 2026 (#643)"
#: Papers the owner decided after the 27 December review: the source their rows cite instead.
REVIEWED_LATER = {
    "32917775": "owner's decision, 28 December 2026 (#647): recessive-model results leave the Store",
    "34187551": "owner's decision, 1 January 2027 (#647): an effect on no single scale leaves the Store",
}


def _read(path: Path) -> list[dict[str, str]]:
    with record_files.open_text(path) as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def _clean(text: str) -> str:
    return " ".join(text.replace("\t", " ").split())


def _genotype_sd(root: Path) -> list[dict[str, str]]:
    """The genotype-SD review's published rows: the candidates are the splice's to decide."""
    return [row for row in _read(root / REVIEW / "genotype-sd.tsv") if row["set"] == "published"]


def _candidates(root: Path, published: dict[str, dict[str, str]]) -> list[dict[str, str]]:
    """The splice candidates' rows; refuses a repeat, or one the Store already holds on another scale.

    Once a candidate is spliced in it is a built row on the scale its row decided, which stands.
    """
    rows = _read(root / CANDIDATES)
    seen: set[str] = set()
    for row in rows:
        analysis_id, held = row["analysis_id"], published.get(row["analysis_id"])
        if analysis_id in seen:
            raise ValueError(f"{analysis_id}: named twice in {CANDIDATES.name}")
        seen.add(analysis_id)
        if held is not None and held["exclude_from_build"] != "true" and held["stored_effect_scale"] != row["scale"]:
            raise ValueError(f"{analysis_id}: a splice candidate for {row['scale']}, and built on {held['stored_effect_scale']}")
    return rows


def _joint_tests(root: Path) -> list[dict[str, str]]:
    """The owner's frozen joint tests, each still declared ``joint_2df`` in the release's table."""
    declared = {row["analysis_id"] for row in _read(root / P_VALUE_TESTS) if row["p_value_test"] == JOINT_TESTS}
    rows = _read(root / JOINT_REVIEW)
    undeclared = sorted(row["analysis_id"] for row in rows if row["analysis_id"] not in declared)
    if undeclared:
        raise ValueError(f"{', '.join(undeclared)}: removed as joint tests, but p-value-tests.tsv declares no joint_2df")
    return rows


def derive(root: Path) -> tuple[str, str, str]:
    """The three tables' text, from the review files and the published ``analyses.tsv``."""
    decisions, hits, exclusions = _derive(root)
    return (_render(EFFECT_SCALE_DECISION_COLUMNS, decisions), _render(HITS_DECISION_COLUMNS, hits),
            _render(REVIEWED_EXCLUSION_COLUMNS, exclusions))


def _derive(root: Path) -> tuple[dict[str, dict[str, str]], ...]:
    published = {row["analysis_id"]: row for row in _read(root / BUNDLE)}
    review = _read(root / REVIEW / "published.tsv")
    genotype_sd = _genotype_sd(root)
    removed_later = {row["analysis_id"] for row in genotype_sd if row["owner_decision"].split(" ")[0] in REMOVALS}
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
                "scale": scale, "repair": "" if repair == ORIGINAL else repair,
                "n_cases": counts[0], "n_controls": counts[1],
                "source": source, "reason": _clean(f"{decision}: {row['model']}"),
            }
        elif kind == "rescale" and analysis_id not in decisions:
            raise ValueError(f"{analysis_id}: the owner approved its rescale, but rescale-ogs-00011.tsv lacks it")
        if "hits" in row["old_disposition"] and decision != KEPT_AS_PUBLISHED and (
            kind in ("keep", "rescale") or (kind == "rebuild" and repair in HITS_ACCEPTED_REBUILDS)
        ):
            hits[analysis_id] = {
                "source": source, "reason": _clean(f"{row['owner_decision']}: {row['reason'] or row['model']}"),
            }
    for row in _read(root / REVIEW / "sd-labelled.tsv"):
        analysis_id = row["analysis_id"]
        if analysis_id in decisions or analysis_id in removed_later or any(
            r["analysis_id"] == analysis_id for r in review
        ):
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
    for row in genotype_sd:
        analysis_id, decision = row["analysis_id"], row["owner_decision"].split(" ")[0]
        kind, _, repair = decision.partition(":")
        if kind != "rebuild":
            continue
        if analysis_id in decisions:
            raise ValueError(f"{analysis_id}: rebuilt by the genotype-SD review and decided before")
        log_odds = repair != "per_genotype_sd"
        if log_odds and not (row["true_scale"] == "log_odds" and row["n_cases"] and row["n_controls"]):
            raise ValueError(f"{analysis_id}: {repair} gives log odds from counts, which its row lacks")
        decisions[analysis_id] = {
            "scale": "log_or" if log_odds else SCALES[row["true_scale"]], "repair": repair,
            "n_cases": row["n_cases"] if log_odds else "", "n_controls": row["n_controls"] if log_odds else "",
            "source": f"PMID {row['pmid']}; {GENOTYPE_SD_REVIEWED}",
            "reason": _clean(f"{decision}: {row['model']}; counts {row['count_source'] or 'none'}"),
        }
    for analysis_id, row in HITS_FOUND_AT_RENDER.items():
        if analysis_id in hits or analysis_id not in decisions:
            raise ValueError(f"{analysis_id}: its hits are kept after a rebuild, but it has a hits decision or no rebuild")
        hits[analysis_id] = dict(row)
    for analysis_id in ROUNDED_SE:
        if analysis_id in decisions:
            raise ValueError(f"{analysis_id}: its SEs are rebuilt from P, and it is decided before")
        decisions[analysis_id] = {
            "scale": published[analysis_id]["stored_effect_scale"], "repair": "se_from_p",
            "n_cases": "", "n_controls": "", "source": ROUNDED_SE_SOURCE,
            "reason": "rebuild:se_from_p: rounded SEs; SE = |beta| / z(P)",
        }
    exclusions: dict[str, dict[str, str]] = {}
    for row in _read(root / DIRECTIONS):
        analysis_id, decision = row["analysis_id"], row["owner_decision"]
        kind, _, repair = decision.partition(":")
        if kind in REMOVALS:
            decisions.pop(analysis_id, None)
            hits.pop(analysis_id, None)
            exclusions[analysis_id] = {"source": DIRECTIONS_SOURCE, "reason": _clean(f"{decision}: {row['reason']}")}
        elif analysis_id in decisions:
            raise ValueError(f"{analysis_id}: its effects are reversed, and its scale is decided before")
        else:
            decisions[analysis_id] = {
                "scale": published[analysis_id]["stored_effect_scale"], "repair": repair,
                "n_cases": "", "n_controls": "", "source": DIRECTIONS_SOURCE,
                "reason": _clean(f"{decision}: {row['reason']}"),
            }
    for row, reviewed in [*((r, REVIEWED) for r in review), *((r, GENOTYPE_SD_REVIEWED) for r in genotype_sd)]:
        if row["owner_decision"].split(" ")[0] in REMOVALS:
            exclusions[row["analysis_id"]] = {
                "source": f"PMID {row['pmid']}; {REVIEWED_LATER.get(row['pmid'], reviewed)}",
                "reason": _clean(f"{row['owner_decision']}: {row['reason'] or row['model']}"),
            }
    for row in _joint_tests(root):
        exclusions[row["analysis_id"]] = {"source": JOINT_SOURCE, "reason": _clean(f"joint_2df: {row['reason']}")}
    for row in _candidates(root, published):
        analysis_id = row["analysis_id"]
        if analysis_id in decisions or analysis_id in exclusions:
            raise ValueError(f"{analysis_id}: a splice candidate, and decided as a published Analysis")
        decisions[analysis_id] = {column: row[column] for column in EFFECT_SCALE_DECISION_COLUMNS[1:]}
    both = sorted(set(exclusions) & (set(decisions) | set(hits)))
    if both:
        raise ValueError(f"{', '.join(both)}: excluded, and decided in another table too")
    return decisions, hits, exclusions


def cross_check(root: Path) -> dict[str, object]:
    """Hold the committed tables to every decision, the other way round, and total them.

    Every published Analysis that ``effect-scale-review/`` or the issue decides is in exactly
    one of the scale and exclusion tables, or in neither where the decision kept it as it is;
    each scale row has its source's counts; a hits row only where a kept disagreement was
    decided; and no table holds an Analysis nothing decided. A later decision overrides an
    earlier one: a removal any review, the paper review's rebuild the 26 December scale. Two
    reviews that put one Analysis in different tables otherwise are refused.
    Raises ``ValueError`` naming every Analysis out of place.
    """
    published = {row["analysis_id"]: row for row in _read(root / BUNDLE)}
    tables = {
        "effect_scale_decisions": {r["analysis_id"]: r for r in _read(root / DECISIONS)},
        "hits_decisions": {r["analysis_id"]: r for r in _read(root / HITS)},
        "reviewed_exclusions": {r["analysis_id"]: r for r in _read(root / EXCLUSIONS)},
    }
    # analysis_id -> (decision, table or None for kept, counts the scale row must carry or None)
    wanted: dict[str, tuple[str, str | None, tuple[str, str] | None]] = {}

    def decide(analysis_id: str, decision: str, table: str | None, counts: tuple[str, str] | None) -> None:
        if analysis_id not in published:
            raise ValueError(f"{analysis_id}: decided ({decision}), but not a published Analysis")
        earlier = wanted.get(analysis_id)
        if earlier is not None and earlier[1] != table and "reviewed_exclusions" not in (earlier[1], table):
            raise ValueError(f"{analysis_id}: decided as {earlier[0]} and as {decision}")
        if earlier is None or table == "reviewed_exclusions" or earlier[1] != "reviewed_exclusions":
            wanted[analysis_id] = (decision, table, counts)

    for row in _read(root / REVIEW / "sd-labelled.tsv"):
        decide(row["analysis_id"], f"sd review: rebuild from source ({row['basis']})", "effect_scale_decisions",
               (row["n_cases"], row["n_controls"]))
    for row in _read(root / REVIEW / "rescale-ogs-00011.tsv"):
        held = published[row["analysis_id"]]
        decide(row["analysis_id"], f"rescale: {row['basis']}", "effect_scale_decisions",
               (row["n_cases"] or held["n_cases"], row["n_controls"] or held["n_controls"]))
    for rows, label in ((_read(root / REVIEW / "published.tsv"), "paper review"), (_genotype_sd(root), "genotype-SD review")):
        for row in rows:
            decision = row["owner_decision"].split(" ")[0]
            kind = decision.partition(":")[0]
            if kind in REMOVALS:
                decide(row["analysis_id"], f"{label}: {decision}", "reviewed_exclusions", None)
            elif kind == "rebuild":
                counts = (row["n_cases"], row["n_controls"])
                if decision == "rebuild:per_genotype_sd" or not all(counts):
                    counts = ("", "")
                decide(row["analysis_id"], f"{label}: {decision}", "effect_scale_decisions", counts)
            elif kind == "keep":
                decide(row["analysis_id"], f"{label}: {decision}", None, None)
            elif kind != "rescale":  # a rescale is the rescale table's row, decided above
                raise ValueError(f"{row['analysis_id']}: an unknown decision {decision!r} in the {label}")
    for analysis_id in ROUNDED_SE:
        decide(analysis_id, "rounded SE: rebuild:se_from_p", "effect_scale_decisions", ("", ""))
    for row in _read(root / DIRECTIONS):
        kind = row["owner_decision"].partition(":")[0]
        if kind in REMOVALS:
            decide(row["analysis_id"], f"directions: {row['owner_decision']}", "reviewed_exclusions", None)
        else:
            decide(row["analysis_id"], f"directions: {row['owner_decision']}", "effect_scale_decisions", ("", ""))
    for row in _joint_tests(root):
        decide(row["analysis_id"], "joint test: joint_2df", "reviewed_exclusions", None)
    for row in _candidates(root, published):
        if row["analysis_id"] in wanted:
            raise ValueError(f"{row['analysis_id']}: a splice candidate, and decided as {wanted[row['analysis_id']][0]}")
        decide(row["analysis_id"], f"splice candidate: {row['repair'] or 'as given'}", "effect_scale_decisions",
               (row["n_cases"], row["n_controls"]))

    problems: list[str] = []
    for analysis_id, (decision, table, counts) in sorted(wanted.items()):
        holding = [name for name in ("effect_scale_decisions", "reviewed_exclusions") if analysis_id in tables[name]]
        if holding != ([table] if table else []):
            problems.append(f"{analysis_id} ({decision}) is in {holding or 'no table'}, not {table or 'neither'}")
        elif counts is not None:
            row = tables["effect_scale_decisions"][analysis_id]
            if (row["n_cases"], row["n_controls"]) != counts:
                problems.append(f"{analysis_id} ({decision}) has counts {row['n_cases']}/{row['n_controls']}, "
                                f"not {counts[0]}/{counts[1]}")
        if analysis_id in tables["hits_decisions"] and table == "reviewed_exclusions":
            problems.append(f"{analysis_id} ({decision}) is excluded, and has a hits decision")
    for name, rows in tables.items():
        for analysis_id in sorted(set(rows) - set(wanted)):
            problems.append(f"{analysis_id} is in {name}, but nothing decides it")
    if problems:
        raise ValueError("the tables and the decisions disagree:\n  " + "\n  ".join(problems))
    return {
        "tables": {name: len(rows) for name, rows in tables.items()},
        "decided": len(wanted),
        "decisions": dict(sorted(Counter(decision for decision, _, _ in wanted.values()).items())),
        "by_table": dict(sorted(Counter(table or "kept" for _, table, _ in wanted.values()).items())),
    }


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
    parser.add_argument("--totals", action="store_true",
                        help="cross-check the committed tables and print their totals as JSON")
    args = parser.parse_args(argv)
    if args.totals:
        print(json.dumps(cross_check(args.repo_root), indent=2))
        return 0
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
