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
import math
import re
from collections.abc import Callable
from typing import Any
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ogstores.bundle import COUNTED_REPAIRS

__all__ = [
    "ANCESTRY_ADMISSION_COLUMNS",
    "AncestryAdmission",
    "read_ancestry_admissions",
    "DIRECTION_CHECK_COLUMNS",
    "DIRECTION_OUTCOMES",
    "NEGATIVE_EXPECTED_VALUES",
    "DirectionCheck",
    "SCREEN_COLUMNS",
    "ScaleScreen",
    "read_direction_checks",
    "read_scale_screen",
    "EFFECT_SCALE_DECISION_COLUMNS",
    "EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS",
    "EFFECT_SCALE_DECISION_SCALES",
    "DECLARED_STANDARDISED",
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
    "SAMPLE_SIZE_OVERRIDE_COLUMNS",
    "SampleSizeOverride",
    "read_sample_size_overrides",
    "SAMPLE_SIZE_CONFIRMATION_COLUMNS",
    "SampleSizeConfirmation",
    "read_sample_size_confirmations",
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
#: Columns a decisions table may add after ``reason``, in this order (#647): ``original_sd_method``
#: ``declared_standardised`` for a source already per SD of the trait, which is built so, nothing
#: estimated or divided, and ``implied_sd``, the SD its SEs imply that the reviewer accepts, needed
#: where the screen's measurement for its bytes is outside `DECLARED_SD_BAND`
#: (``candidate_workflow.scale_verdict_refusal``). A table without them is read as blank.
EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS: tuple[str, ...] = ("original_sd_method", "implied_sd")
#: The one method a decision may declare: the source's effects are per SD of the trait already.
DECLARED_STANDARDISED = "declared_standardised"
#: The Stored Effect Scales a decision may name (opengwasdb ``StoredEffectScale``).
EFFECT_SCALE_DECISION_SCALES: tuple[str, ...] = ("sd", "log_or", "log_hazard")
#: The repairs that convert a source to log odds, from its case fraction: the decision
#: must name log odds and the counts the repair used (``source_repair``).
#: The counted repairs, every one of which gives log odds from the counts it converted with.
_LOG_ODDS_REPAIRS: frozenset[str] = frozenset(COUNTED_REPAIRS)
HITS_DECISION_COLUMNS: tuple[str, ...] = ("analysis_id", "source", "reason")
#: ``release_policy.reviewed_exclusions`` (#643): an Analysis the owner ordered out of the
#: release, with the review that decided it and why. Generation excludes it, whatever its record says.
REVIEWED_EXCLUSION_COLUMNS: tuple[str, ...] = ("analysis_id", "source", "reason")

#: ``release_policy.ancestry_admissions`` (ADR 0046 §5, #647): a reviewer's admission of an Analysis
#: whose Source Ancestry Label is mixed or names another ancestry, so that its fit alone would not
#: admit it to a single-ancestry Hybrid; bound to the checksum of the file it is read from.
ANCESTRY_ADMISSION_COLUMNS: tuple[str, ...] = ("analysis_id", "source_sha256", "source", "reason")

#: ``release_policy.sample_size_overrides`` (#647): an Analysis whose recorded total is wrong and
#: whose file is right (an MZ twin study that records individuals where the file counts pairs). The
#: engine estimates the phenotype SD from the total, so a wrong one mis-scales every effect.
SAMPLE_SIZE_OVERRIDE_COLUMNS: tuple[str, ...] = ("analysis_id", "sample_size", "source", "reason")

#: ``release_policy.sample_size_confirmations`` (#647): a file whose ``n`` the effect-scale screen
#: flagged against its recorded total, looked at, and both found right (a meta-analysis whose extra
#: cohorts' rows reach past the total). It settles the flag for those bytes and changes no number.
SAMPLE_SIZE_CONFIRMATION_COLUMNS: tuple[str, ...] = ("analysis_id", "source_sha256", "source", "reason")

#: ``release_policy.direction_checks`` (ADR 0046 §8, #640, #643): for an Analysis whose frequencies
#: are the LD panel's, the comparison of its effect direction with an independent study of the same
#: trait, bound to the checksum of the file it is read from.
DIRECTION_CHECK_COLUMNS: tuple[str, ...] = (
    "analysis_id", "source_sha256", "compared_with", "variants", "correlation", "outcome", "negative_expected",
    "source", "reason",
)
#: ``passed``: a comparison with an independent study of the same trait agrees; ``failed``: one
#: contradicts it; ``related_only``: it agrees with a related trait, not the same one, so it is admitted
#: ``unverified``; ``none_exists``: there is nothing to compare with, also admitted ``unverified``.
DIRECTION_OUTCOMES: tuple[str, ...] = ("passed", "failed", "related_only", "none_exists")
#: ``negative_expected``: ``yes`` where a ``related_only`` comparison's negative correlation is the
#: relation expected (a protective trait against a risk one, say), with the reason why; blank
#: otherwise. It is read as a flag, never from the reason's prose (#643 F2 review).
NEGATIVE_EXPECTED_VALUES: tuple[str, ...] = ("yes", "")
#: The columns ``release_policy.effect_scale_screen`` reads of ``effect-scale-screen``'s output
#: (ADR 0046 §9): its verdict on the declared scale, bound to the checksum of the file it read.
#: ``measured_status`` is the verdict the file gave, which no ``--decisions`` row rewrites; the
#: screen's ``scale_status`` may carry a reviewed one, and generation never reads it (ADR 0046 §9).
SCREEN_COLUMNS: tuple[str, ...] = ("analysis_id", "checksum", "declared_scale", "measured_status")

#: A Source Trait Label that names a test other than a 1-df Wald test: "(2df test)",
#: "(2df)", "2-df", "(MR-MEGA)".
_NON_WALD_LABEL = re.compile(r"\b2\s*-?\s*df\b|\bmr-?mega\b", re.IGNORECASE)


class ReviewedTableError(ValueError):
    """A reviewed table that cannot be read as written."""


@dataclass(frozen=True)
class DirectionCheck:
    """One panel-filled Analysis's reviewed effect-direction comparison (ADR 0046 §8)."""

    source_sha256: str
    compared_with: str
    variants: str
    correlation: str
    outcome: str
    negative_expected: str
    source: str
    reason: str

    @property
    def eaf_orientation(self) -> str:
        """What the comparison makes of the Analysis's direction: ``passed``, ``failed`` or ``unverified``."""
        return "unverified" if self.outcome in ("none_exists", "related_only") else self.outcome


@dataclass(frozen=True)
class ScaleScreen:
    """One Analysis's ``effect-scale-screen`` verdict on its declared scale, for the file it read."""

    checksum: str
    declared_scale: str
    measured_status: str
    #: The screen's check of the file's ``n`` against the recorded total (#647): ``flag``, ``pass``
    #: or ``untested``, and why; blank where the screen predates the check.
    n_status: str = ""
    n_reason: str = ""
    #: The SD the file's SEs imply under the recorded total, ``median(SE * sqrt(2p(1-p) N))``: the
    #: estimate the build's source-MAF tier would divide by. Blank where the screen measured none.
    implied_sd: str = ""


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
    #: ``declared_standardised`` where the source's effects are per SD of the trait already (#647).
    original_sd_method: str = ""
    #: The implied SD the reviewer accepts for a declared row, where the screen's is far from 1.
    implied_sd: str = ""

    @property
    def declared_standardised(self) -> bool:
        return self.original_sd_method == DECLARED_STANDARDISED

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
    return _read_rows(path, EFFECT_SCALE_DECISION_COLUMNS, "effect scale decision", _effect_scale_decision,
                      optional=EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS)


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


@dataclass(frozen=True)
class AncestryAdmission:
    """A reviewer's admission of one Analysis whose source label disagrees (ADR 0046 §5)."""

    source_sha256: str
    source: str
    reason: str


def read_ancestry_admissions(path: Path | None) -> dict[str, AncestryAdmission]:
    """``analysis_id -> AncestryAdmission``, or ``{}`` when the release names no table."""
    return _read_rows(path, ANCESTRY_ADMISSION_COLUMNS, "ancestry admission", _ancestry_admission)


def _ancestry_admission(cells: dict[str, str]) -> AncestryAdmission:
    admission = AncestryAdmission(**{name: cells[name] for name in ANCESTRY_ADMISSION_COLUMNS[1:]})
    if not re.fullmatch(r"[0-9a-f]{64}", admission.source_sha256):
        raise ValueError(f"source_sha256 must be the sha256 of the file read, not {admission.source_sha256!r}")
    if not admission.source:
        raise ValueError("source must be non-empty: where the admission is recorded")
    return admission


@dataclass(frozen=True)
class SampleSizeOverride:
    """One Analysis's reviewed total, in place of its metadata's (#647)."""

    sample_size: str
    source: str
    reason: str


def read_sample_size_overrides(path: Path | None) -> dict[str, SampleSizeOverride]:
    """``analysis_id -> SampleSizeOverride``, or ``{}`` when the release names no table."""
    return _read_rows(path, SAMPLE_SIZE_OVERRIDE_COLUMNS, "sample size override", _sample_size_override)


def _sample_size_override(cells: dict[str, str]) -> SampleSizeOverride:
    override = SampleSizeOverride(**{name: cells[name] for name in SAMPLE_SIZE_OVERRIDE_COLUMNS[1:]})
    if not re.fullmatch(r"[1-9][0-9]*", override.sample_size):
        raise ValueError(f"sample_size must be a positive whole number, not {override.sample_size!r}")
    if not override.source:
        raise ValueError("source must be non-empty: where the corrected total is agreed")
    return override


@dataclass(frozen=True)
class SampleSizeConfirmation:
    """A reviewer's finding that one file's ``n`` and its recorded total are both right (#647)."""

    source_sha256: str
    source: str
    reason: str


def read_sample_size_confirmations(path: Path | None) -> dict[str, SampleSizeConfirmation]:
    """``analysis_id -> SampleSizeConfirmation``, or ``{}`` when the release names no table."""
    return _read_rows(path, SAMPLE_SIZE_CONFIRMATION_COLUMNS, "sample size confirmation", _sample_size_confirmation)


def _sample_size_confirmation(cells: dict[str, str]) -> SampleSizeConfirmation:
    found = SampleSizeConfirmation(**{name: cells[name] for name in SAMPLE_SIZE_CONFIRMATION_COLUMNS[1:]})
    if not re.fullmatch(r"[0-9a-f]{64}", found.source_sha256):
        raise ValueError(f"source_sha256 must be the sha256 of the file read, not {found.source_sha256!r}")
    if not found.source:
        raise ValueError("source must be non-empty: where both are found right")
    return found


def read_direction_checks(path: Path | None) -> dict[str, DirectionCheck]:
    """``analysis_id -> DirectionCheck``, or ``{}`` when the release names no table."""
    return _read_rows(path, DIRECTION_CHECK_COLUMNS, "direction check", _direction_check)


def _direction_check(cells: dict[str, str]) -> DirectionCheck:
    check = DirectionCheck(**{name: cells[name] for name in DIRECTION_CHECK_COLUMNS[1:]})
    if not re.fullmatch(r"[0-9a-f]{64}", check.source_sha256):
        raise ValueError(f"source_sha256 must be the sha256 of the file read, not {check.source_sha256!r}")
    if check.outcome not in DIRECTION_OUTCOMES:
        raise ValueError(f"outcome must be one of {', '.join(DIRECTION_OUTCOMES)}, not {check.outcome!r}")
    if not check.source:
        raise ValueError("source must be non-empty: where the comparison is recorded")
    if check.outcome == "none_exists":
        if check.compared_with or check.variants or check.correlation:
            raise ValueError("none_exists compares with nothing: compared_with, variants and correlation are blank")
        return check
    if not check.compared_with:
        raise ValueError(f"a {check.outcome} comparison names what it compared with")
    if not re.fullmatch(r"[1-9][0-9]*", check.variants):
        raise ValueError(f"variants must be the positive count compared, not {check.variants!r}")
    if check.correlation:
        try:
            r = float(check.correlation)
        except ValueError:
            raise ValueError(f"correlation must be a number, not {check.correlation!r}") from None
        if not -1 <= r <= 1:
            raise ValueError(f"correlation must be in [-1, 1], not {check.correlation}")
    if check.negative_expected not in NEGATIVE_EXPECTED_VALUES:
        raise ValueError(f"negative_expected is 'yes' or blank, not {check.negative_expected!r}")
    negative = bool(check.correlation) and float(check.correlation) < 0
    if check.outcome == "related_only":
        if not check.correlation:
            raise ValueError("a related_only comparison gives its correlation")
        if negative and check.negative_expected != "yes":
            raise ValueError(
                f"a related_only comparison with a negative correlation ({check.correlation}) agrees only where "
                "the inverse relation is expected: negative_expected must be 'yes', and its reason say why"
            )
    if check.negative_expected and not (check.outcome == "related_only" and negative):
        raise ValueError("negative_expected applies only to a related_only comparison with a negative correlation")
    return check


def read_scale_screen(path: Path | None) -> dict[str, ScaleScreen]:
    """``analysis_id -> ScaleScreen`` from ``effect-scale-screen --out``, or ``{}`` when the release names none.

    The screen's own columns: only those this reads are required, and a row with no ``checksum``
    is refused, since nothing then binds its verdict to the file a run resolves.
    """
    if path is None:
        return {}
    if not path.is_file():
        raise ReviewedTableError(f"effect-scale screen not found: {path}")
    found: dict[str, ScaleScreen] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        missing = [c for c in SCREEN_COLUMNS if c not in (reader.fieldnames or ())]
        if missing:
            raise ReviewedTableError(f"{path}: an effect-scale-screen output needs the columns {', '.join(missing)}")
        for number, row in enumerate(reader, 2):
            cells = {name: (row.get(name) or "").strip() for name in SCREEN_COLUMNS}
            analysis_id = cells["analysis_id"]
            if not analysis_id or not re.fullmatch(r"[0-9a-f]{64}", cells["checksum"]):
                raise ReviewedTableError(f"{path}:{number}: analysis_id and the sha256 checksum it screened are needed")
            if analysis_id in found:
                raise ReviewedTableError(f"{path}:{number}: duplicate analysis_id {analysis_id!r}")
            found[analysis_id] = ScaleScreen(cells["checksum"], cells["declared_scale"], cells["measured_status"],
                                             (row.get("n_status") or "").strip(), (row.get("n_reason") or "").strip(),
                                             (row.get("implied_sd") or "").strip())
    return found


def _non_empty_source(raw: str) -> str:
    if not raw:
        raise ValueError("source must be non-empty: where the decision was read")
    return raw


def _effect_scale_decision(cells: dict[str, str]) -> EffectScaleDecision:
    # Imported here: the repair vocabulary is the repair tool's, which needs nothing of this module.
    from manifest_generation.source_repair import REPAIRS

    repairs = list(REPAIRS)

    decision = EffectScaleDecision(**{name: cells[name] for name in
                                      (*EFFECT_SCALE_DECISION_COLUMNS[1:], *EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS)})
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
    if decision.original_sd_method not in ("", DECLARED_STANDARDISED):
        raise ValueError(f"original_sd_method must be blank or {DECLARED_STANDARDISED}, not "
                         f"{decision.original_sd_method!r}")
    if decision.declared_standardised:
        # The source's own effects are per SD of the trait (#647): nothing converts them, and nothing
        # divides them by an SD estimated from their SEs.
        if decision.scale != "sd":
            raise ValueError(f"{DECLARED_STANDARDISED} says the effects are already per SD of the trait, so its "
                             f"scale is sd, not {decision.scale!r}")
        if decision.repair or decision.n_cases:
            raise ValueError(f"{DECLARED_STANDARDISED} names no repair and no counts: the source is built as it is")
    if decision.implied_sd:
        if not decision.declared_standardised:
            raise ValueError(f"implied_sd is stated only beside {DECLARED_STANDARDISED}")
        try:
            implied = float(decision.implied_sd)
        except ValueError:
            implied = math.nan
        if not (math.isfinite(implied) and implied > 0):
            raise ValueError(f"implied_sd must be a positive number, not {decision.implied_sd!r}")
    if decision.repair == "z_to_beta":
        # Per SD of the trait, estimated from Z, frequency and n (ADR 0046 §9): no counts enter it.
        if decision.scale != "sd":
            raise ValueError(f"repair z_to_beta gives SD units, so its scale is sd, not {decision.scale!r}")
        if decision.n_cases:
            raise ValueError("repair z_to_beta reads no case and control counts; leave them blank")
    if decision.repair == "or_to_log_or" and decision.scale != "log_or":
        raise ValueError(f"repair or_to_log_or gives log odds, so its scale is log_or, not {decision.scale!r}")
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
    path: Path | None, columns: tuple[str, ...], what: str, check: Callable[[dict[str, str]], Any],
    *, optional: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Every reviewed table's rules: exact headers, one row per non-empty ``analysis_id``,
    a non-empty ``reason`` (the last of ``columns``), and ``check`` on the stripped cells.
    ``optional`` columns may follow, all of them in order; a table without them reads them blank."""
    if path is None:
        return {}
    if not path.is_file():
        raise ReviewedTableError(f"{what} table not found: {path}")
    found: dict[str, Any] = {}
    reason = columns[-1]
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if reader.fieldnames == [*columns, *optional]:
            columns = (*columns, *optional)
        elif reader.fieldnames != list(columns):
            raise ReviewedTableError(
                f"{path}: expected exact TSV headers {columns!r}"
                + (f", optionally followed by {optional!r}" if optional else ""))
        for number, row in enumerate(reader, 2):
            if None in row or any(value is None for value in row.values()):
                raise ReviewedTableError(f"{path}:{number}: malformed {what} row")
            cells = {name: row[name].strip() for name in columns}
            cells.update({name: "" for name in optional if name not in cells})
            analysis_id = cells["analysis_id"]
            if not analysis_id or not cells[reason]:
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
