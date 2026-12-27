"""The reviewed per-Analysis tables opengwasdb#371 added to a release's policy.

A Store keeps z (= beta/se) and answers a query with the p of z, so the
resolver reads each source's p only to check beta/se against it
(opengwasdb ADR 0069). That check is meaningful only when the p is the Wald p
of the stored coefficient. The engine therefore requires every resolver
manifest row to declare ``p_value_test`` (opengwasdb ADR 0085):

- ``wald_1df`` is checked;
- ``joint_2df`` skips the check;
- ``mr_mega`` is refused unread.

The owner ruled on 20 Nov 2026 to drop the MR-MEGA Analyses, and to give the
Analyses whose low-frequency rows contradict their p a higher MAF floor.

``release_policy.p_value_tests`` lists every Analysis whose p is not a
``wald_1df``, and any Analysis whose label suggests otherwise but is one. Every
unlisted Analysis is ``wald_1df``, unless its Source Trait Label names a 2-df
test or MR-MEGA. Such an Analysis is refused until the table declares it, so a
new release cannot take the ``wald_1df`` reading by silence.

``release_policy.maf_threshold_overrides`` replaces ``defaults.maf_threshold``
for the Analyses it lists. Each value is the one #371's whole-file measurement
chose, and each reason records it.

``release_policy.effect_scale_decisions`` (ADR 0046 §9, #643) records, for each
Analysis whose scale a reviewer settled, its true Stored Effect Scale, the source
repair that puts its file on that scale, the case and control counts and the
source and reason. It is the same file ``effect-scale-screen --decisions`` reads,
so the screen and the generator cannot disagree about an Analysis's scale.
``release_policy.hits_decisions`` (opengwasdb ADR 0124) is the file
``effect-scale-screen --hits-decisions`` reads: a reviewer read the paper of an
Analysis whose Top Hits by beta/SE and by P disagree, and admits it.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Callable
from typing import Any
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

__all__ = [
    "EFFECT_SCALE_DECISION_COLUMNS",
    "EFFECT_SCALE_DECISION_SCALES",
    "EffectScaleDecision",
    "HITS_DECISION_COLUMNS",
    "REVIEWED_EXCLUSION_COLUMNS",
    "read_reviewed_exclusions",
    "read_effect_scale_decisions",
    "read_hits_decisions",
    "MAF_THRESHOLD_OVERRIDE_COLUMNS",
    "P_VALUE_TEST_COLUMNS",
    "P_VALUE_TESTS",
    "ReviewedValue",
    "ReviewedTableError",
    "declared_p_value_test",
    "read_maf_threshold_overrides",
    "read_p_value_tests",
    "read_case_count_overrides",
]

#: The values the engine accepts (opengwasdb ``PValueTest``).
P_VALUE_TESTS: tuple[str, ...] = ("wald_1df", "joint_2df", "mr_mega")
#: The test an Analysis the table does not list is read as.
UNLISTED_P_VALUE_TEST = "wald_1df"
P_VALUE_TEST_COLUMNS: tuple[str, ...] = ("analysis_id", "p_value_test", "reason")
MAF_THRESHOLD_OVERRIDE_COLUMNS: tuple[str, ...] = ("analysis_id", "maf_threshold", "reason")
CASE_COUNT_OVERRIDE_COLUMNS: tuple[str, ...] = ("analysis_id", "n_cases", "reason")
EFFECT_SCALE_DECISION_COLUMNS: tuple[str, ...] = (
    "analysis_id", "scale", "repair", "n_cases", "n_controls", "source", "reason",
)
#: The Stored Effect Scales a decision may name (opengwasdb ``StoredEffectScale``).
EFFECT_SCALE_DECISION_SCALES: tuple[str, ...] = ("sd", "log_or", "log_hazard")
#: The repairs that convert a source to log odds, from its case fraction: the decision
#: must name log odds and the counts the repair used (``source_repair``).
_LOG_ODDS_REPAIRS: frozenset[str] = frozenset(
    {"linear_0_1", "neff_z_to_log_or", "per_genotype_sd_standardised", "per_genotype_sd_lmor"}
)
HITS_DECISION_COLUMNS: tuple[str, ...] = ("analysis_id", "source", "reason")
#: ``release_policy.reviewed_exclusions`` (#643): an Analysis the owner ordered out of the
#: release, with the review that decided it and why. Generation excludes it, whatever its record says.
REVIEWED_EXCLUSION_COLUMNS: tuple[str, ...] = ("analysis_id", "source", "reason")

#: A Source Trait Label that names a test other than a 1-df Wald test: "(2df test)",
#: "(2df)", "2-df", "(MR-MEGA)".
_NON_WALD_LABEL = re.compile(r"\b2\s*-?\s*df\b|\bmr-?mega\b", re.IGNORECASE)


class ReviewedTableError(ValueError):
    """A reviewed table that cannot be read as written."""


@dataclass(frozen=True)
class ReviewedValue:
    """One reviewed row: the value and the reason a person recorded for it."""

    value: str
    reason: str


@dataclass(frozen=True)
class EffectScaleDecision:
    """One Analysis's reviewed scale (ADR 0046 §9).

    ``scale`` is the Stored Effect Scale the Analysis is built on. ``repair`` is the
    ``source_repair`` repair its source must carry, blank for none: the original is
    already on ``scale`` (as for an ``undo_sd`` rescale, log odds that no SD should
    have divided). ``n_cases`` and ``n_controls`` are both blank, keeping the study
    metadata's, or both whole and positive.
    """

    scale: str
    repair: str
    n_cases: str
    n_controls: str
    source: str
    reason: str

    @property
    def counts(self) -> tuple[str, str] | None:
        return (self.n_cases, self.n_controls) if self.n_cases else None


def read_p_value_tests(path: Path | None) -> dict[str, ReviewedValue]:
    """``analysis_id -> (p_value_test, reason)``, or ``{}`` when the release names no table."""
    return _read(path, P_VALUE_TEST_COLUMNS, "p-value test", _p_value_test)


def read_maf_threshold_overrides(path: Path | None) -> dict[str, ReviewedValue]:
    """``analysis_id -> (maf_threshold, reason)``, or ``{}`` when the release names no table."""
    return _read(path, MAF_THRESHOLD_OVERRIDE_COLUMNS, "MAF threshold override", _maf_threshold)


def read_case_count_overrides(path: Path | None) -> dict[str, ReviewedValue]:
    """``analysis_id -> (n_cases, reason)``, or ``{}`` when the release names no table."""
    return _read(path, CASE_COUNT_OVERRIDE_COLUMNS, "case count override", _case_count)


def read_effect_scale_decisions(path: Path | None) -> dict[str, EffectScaleDecision]:
    """``analysis_id -> EffectScaleDecision``, or ``{}`` when the release names no table."""
    return _read_rows(path, EFFECT_SCALE_DECISION_COLUMNS, "effect scale decision", _effect_scale_decision)


def read_hits_decisions(path: Path | None) -> dict[str, ReviewedValue]:
    """``analysis_id -> (source, reason)``, or ``{}`` when the release names no table."""
    return _read(path, HITS_DECISION_COLUMNS, "hits decision", _non_empty_source)


def read_reviewed_exclusions(path: Path | None) -> dict[str, ReviewedValue]:
    """``analysis_id -> (source, reason)``, or ``{}`` when the release names no table."""
    return _read(path, REVIEWED_EXCLUSION_COLUMNS, "reviewed exclusion", _non_empty_source)


def declared_p_value_test(
    analysis_id: str, source_label: str, declared: dict[str, ReviewedValue] | None
) -> str:
    """The ``p_value_test`` cell for one Analysis.

    A listed Analysis takes its reviewed value. An unlisted one is ``wald_1df``,
    unless its label names another test: that is refused, naming the label.
    """
    found = (declared or {}).get(analysis_id)
    if found is not None:
        return found.value
    if _NON_WALD_LABEL.search(source_label):
        raise ReviewedTableError(
            f"{analysis_id}: its label {source_label!r} names a test other than a 1-df Wald "
            "test, and release_policy.p_value_tests does not declare its p_value_test "
            "(opengwasdb#371). Measure what its p_value column holds and list it."
        )
    return UNLISTED_P_VALUE_TEST


def _p_value_test(raw: str) -> str:
    if raw not in P_VALUE_TESTS:
        raise ValueError(f"p_value_test must be one of {', '.join(P_VALUE_TESTS)}, not {raw!r}")
    return raw


def _case_count(raw: str) -> str:
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise ValueError(f"n_cases must be a positive whole number, not {raw!r}")
    return raw


def _maf_threshold(raw: str) -> str:
    try:
        number = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"maf_threshold must be a number in (0, 0.5], not {raw!r}") from exc
    if not number.is_finite() or not 0 < number <= Decimal("0.5"):
        raise ValueError(f"maf_threshold must be a number in (0, 0.5], not {raw!r}")
    return raw


def _non_empty_source(raw: str) -> str:
    if not raw:
        raise ValueError("source must be non-empty: where the decision was read")
    return raw


def _effect_scale_decision(cells: dict[str, str]) -> EffectScaleDecision:
    # Imported here: the repair vocabulary is the repair tool's, which needs nothing of this module,
    # with every counted repair of the copies' contract: one decided before the tool can make it
    # leaves its Analysis refused at resolution, its copy not yet acquired (ADR 0046 §9).
    from manifest_generation.source_repair import REPAIRS
    from ogstores.bundle import COUNTED_REPAIRS

    repairs = [*REPAIRS, *(name for name in COUNTED_REPAIRS if name not in REPAIRS)]

    decision = EffectScaleDecision(**{name: cells[name] for name in EFFECT_SCALE_DECISION_COLUMNS[1:]})
    if decision.scale not in EFFECT_SCALE_DECISION_SCALES:
        raise ValueError(
            f"scale must be one of {', '.join(EFFECT_SCALE_DECISION_SCALES)}, not {decision.scale!r}"
        )
    if decision.repair and decision.repair not in repairs:
        raise ValueError(f"repair must be blank or one of {', '.join(repairs)}, not {decision.repair!r}")
    if not decision.source:
        raise ValueError("source must be non-empty: where the decision was read")
    if bool(decision.n_cases) != bool(decision.n_controls):
        raise ValueError("n_cases and n_controls are both blank or both given")
    if decision.n_cases:
        _case_count(decision.n_cases)
        if not re.fullmatch(r"[1-9][0-9]*", decision.n_controls):
            raise ValueError(f"n_controls must be a positive whole number, not {decision.n_controls!r}")
    if decision.repair in _LOG_ODDS_REPAIRS:
        if decision.scale != "log_or":
            raise ValueError(f"repair {decision.repair} gives log odds, so its scale is log_or, not {decision.scale!r}")
        if not decision.n_cases:
            raise ValueError(f"repair {decision.repair} needs the case and control counts it converted with")
    return decision


def _read(
    path: Path | None, columns: tuple[str, ...], what: str, check: Callable[[str], str]
) -> dict[str, ReviewedValue]:
    value_column, reason_column = columns[1], columns[2]
    return _read_rows(
        path, columns, what,
        lambda cells: ReviewedValue(check(cells[value_column]), cells[reason_column]),
    )


def _read_rows(
    path: Path | None, columns: tuple[str, ...], what: str, check: Callable[[dict[str, str]], Any]
) -> dict[str, Any]:
    """Every reviewed table's rules: exact headers, one row per non-empty ``analysis_id``,
    a non-empty ``reason`` (the last column), and ``check`` on the stripped cells."""
    if path is None:
        return {}
    if not path.is_file():
        raise ReviewedTableError(f"{what} table not found: {path}")
    found: dict[str, Any] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if reader.fieldnames != list(columns):
            raise ReviewedTableError(f"{path}: expected exact TSV headers {columns!r}")
        for number, row in enumerate(reader, 2):
            if None in row or any(value is None for value in row.values()):
                raise ReviewedTableError(f"{path}:{number}: malformed {what} row")
            cells = {name: row[name].strip() for name in columns}
            analysis_id = cells["analysis_id"]
            if not analysis_id or not cells[columns[-1]]:
                raise ReviewedTableError(
                    f"{path}:{number}: analysis_id and reason must be non-empty"
                )
            if analysis_id in found:
                raise ReviewedTableError(f"{path}:{number}: duplicate analysis_id {analysis_id!r}")
            try:
                found[analysis_id] = check(cells)
            except ValueError as exc:
                raise ReviewedTableError(f"{path}:{number}: {analysis_id}: {exc}") from exc
    return found
