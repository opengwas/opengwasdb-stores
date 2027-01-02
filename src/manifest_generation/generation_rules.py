"""Manifest Generation's own rules for a candidate's analyses.tsv (#250).

The Release Bundle contract (`ogstores.bundle.check`) holds what both workflows
share and what Store Release Build needs to consume a bundle. These rules are
Manifest Generation's policy instead: which columns a generator must resolve,
and how it records the INFO and MAF filters it requests. The emitter runs them
before a candidate lands, and `pixi run bundle-check` runs them over every
committed bundle beside the contract, so nothing escapes either. Both call
`check_with_contract()`, as does any generator that stages its own bundles.

`check()` accumulates every error and never raises, like the contract.
"""

from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ogstores import record_files
from ogstores.bundle import Bundle, CheckResult
from ogstores.bundle import check as check_contract

#: The columns a Manifest Generator resolves for every Analysis.
REQUIRED_COLUMNS: tuple[str, ...] = (
    "assigned_ancestry",
    "ancestry_assignment_method",
    "stored_effect_scale",
    "original_sd_method",
)

# The optional per-Analysis INFO policy columns (stores #175). A requested
# floor (`info_score_threshold`) and an imputation score declaration
# (`imputation_score_column`, `imputation_score_kind`,
# `imputation_score_provenance`) are one policy: a numeric threshold without the
# complete triple, or any triple cell without a numeric threshold, is
# incoherent and rejected. Older bundles may omit all of them.
INFO_SCORE_COLUMNS: tuple[str, ...] = (
    "info_score_threshold",
    "imputation_score_column",
    "imputation_score_kind",
    "imputation_score_provenance",
)
INFO_SCORE_KINDS: frozenset[str] = frozenset({"imputation_info", "imputation_r2"})

# The optional per-Analysis MAF floor column (stores #176). A numeric value is
# the requested floor in [0, 0.5] (0 disables); literal NaN means no validated
# MAF evidence -- no configured default, an exempt genotyping technology, a
# legacy record, or unusable evidence. The pinned OpenGWASDB Analysis schema may
# predate this column, so it is validated here independently rather than being
# left to the core reader.
MAF_THRESHOLD_COLUMN: str = "maf_threshold"


def check_with_contract(
    bundle: Bundle, *, registry_root: Path, resolution_root: Path | str | None = None,
    unchecked: list[str] | None = None,
) -> CheckResult:
    """The contract's errors and these rules', with the contract's tolerated gaps.

    A generated bundle is held to both at once, so no caller can run one and
    forget the other. ``resolution_root`` is where kept receipts are looked for
    (``resolution_agreement.resolution_areas``); ``None`` is the configured root.

    The receipt checks (``release_freshness``, ``increment_agreement``) need the Resolution
    Receipts. ``emit`` passes no ``unchecked`` and always runs them, refusing what it cannot read.
    ``bundle-check`` passes a list: on a host with no resolution root at all, as in CI, which has no
    ``/data``, the checks that would have run are named in it instead of run, and ``emit``,
    ``publish-increment`` and ``release`` run them later. Where the root exists they run as ever,
    and a missing or altered receipt fails (#643 F2 review).
    """
    contract = check_contract(bundle, registry_root=registry_root)
    drops = increment_drop_freshness(bundle)
    due = receipt_checks_due(bundle)
    if unchecked is not None and due and not resolution_root_exists(resolution_root):
        unchecked += due
        receipts: list[str] = []
    else:
        receipts = [*release_freshness(bundle, resolution_root=resolution_root),
                    *increment_agreement(bundle, resolution_root=resolution_root)]
    return CheckResult([*contract, *check(bundle), *drops, *receipts], contract.tolerated)


def increment_drop_freshness(bundle: Bundle, number: int | None = None) -> list[str]:
    """Each open Increment's drops against the owner's reviewed exclusions now (``increment_drops``, #647).

    Needs only the release configs in this checkout, so it runs on every route, CI's included.
    ``number`` checks that Increment alone. An Increment the contract cannot read is the contract's error.
    """
    from manifest_generation.increment_drops import reviewed_drop_errors
    from ogstores import increment

    try:
        increments = increment.load(bundle)
    except increment.IncrementError:
        return []
    return [f"increment {increment.directory_name(inc.number)}: {error}"
            for inc in increments if inc.is_open and number in (None, inc.number)
            for error in reviewed_drop_errors(bundle, inc)]


def resolution_root_exists(resolution_root: Path | str | None = None) -> bool:
    """Whether the resolution root (``resolution_root``, else the configured one) is a directory here."""
    from manifest_generation.resolution_area import ResolutionAreaError, resolution_root as configured

    try:
        return (Path(resolution_root) if resolution_root is not None else configured()).is_dir()
    except (ResolutionAreaError, OSError):
        return False


def receipt_checks_due(bundle: Bundle) -> list[str]:
    """The receipt checks ``bundle`` is held to, by what they compare; ``[]`` when none apply."""
    from ogstores import increment

    due: list[str] = []
    release = bundle.release if isinstance(bundle.release, dict) else {}
    snapshot = release.get("source_snapshot") if isinstance(release.get("source_snapshot"), dict) else {}
    if bundle.status in UNPUBLISHED_RELEASE_STATUSES and snapshot.get("resolver_receipt"):
        due.append(f"the {bundle.status} release's rows against the reviewed decisions now in force")
    try:
        increments = increment.load(bundle)
    except increment.IncrementError:
        increments = []
    due += [
        f"increment {increment.directory_name(inc.number)}'s receipts against the Store's, and its rows "
        "against the reviewed decisions now in force"
        for inc in increments if inc.is_open and inc.adds_rows
    ]
    return due


#: The Release Statuses of a Store Release not yet built: its rows are still a render, held to the
#: reviewed decisions now in force (``render_decisions``). From ``built`` on they are history.
UNPUBLISHED_RELEASE_STATUSES: frozenset[str] = frozenset({"candidate", "accepted"})


def release_freshness(bundle: Bundle, *, resolution_root: Path | str | None = None) -> list[str]:
    """A candidate or accepted Store Release's rows against the reviewed decisions now in force (#643).

    Read from the receipt its ``release.yaml`` names, through the Resolution Areas generation uses.
    A release no generate-candidate run resolved names no receipt and has nothing to compare; one
    already built is history.
    """
    from manifest_generation import render_decisions, resolution_agreement
    from manifest_generation.resolution_area import ResolutionAreaError

    release = bundle.release if isinstance(bundle.release, dict) else {}
    snapshot = release.get("source_snapshot") if isinstance(release.get("source_snapshot"), dict) else {}
    if bundle.status not in UNPUBLISHED_RELEASE_STATUSES or not snapshot.get("resolver_receipt"):
        return []
    try:
        areas = resolution_agreement.resolution_areas(resolution_root)
        receipt = resolution_agreement.destination_receipt(release, areas=areas)
    except (ResolutionAreaError, OSError, resolution_agreement.AgreementError) as exc:
        return [f"the receipt its rows were resolved under cannot be read to check their reviewed decisions: {exc}"]
    try:
        with record_files.open_text(bundle.analyses_path) as handle:
            rows = list(csv.DictReader(handle, delimiter="\t"))
    except OSError:
        return []  # the contract reports a missing analyses.tsv
    return render_decisions.stale_decisions([("the release's receipt", receipt)], rows)


def increment_agreement(bundle: Bundle, *, resolution_root: Path | str | None = None) -> list[str]:
    """Each open Increment's receipts against the Store's (``resolution_agreement``; ADR 0045 §1, ADR 0046 §1, §2).

    The one check every route passes: the emit holds the Increment it stages to it,
    ``bundle-check`` a finished one. An Increment the contract cannot read is the contract's error.
    Receipts are read through the one lookup generation uses, with the same Resolution Areas.
    """
    from manifest_generation import resolution_agreement
    from manifest_generation.resolution_area import ResolutionAreaError
    from ogstores import increment

    try:
        increments = increment.load(bundle)
    except increment.IncrementError:
        return []
    open_adding = [inc for inc in increments if inc.is_open and inc.adds_rows]
    if not open_adding:
        return []
    try:
        areas = resolution_agreement.resolution_areas(resolution_root)
    except (ResolutionAreaError, OSError) as exc:
        return [f"the resolution root cannot be read to find kept receipts: {exc}"]
    errors = []
    for inc in open_adding:
        found = resolution_agreement.increment_agreement_errors(bundle.release, inc.document, areas=areas)
        found += stale_render(bundle, inc, areas)
        errors += [f"increment {increment.directory_name(inc.number)}: {error}" for error in found]
    return errors


def increment_freshness(bundle: Bundle, number: int, *, resolution_root: Path | str | None = None) -> list[str]:
    """Whether Increment ``number``'s rows still carry the reviewed decisions now in force (#643 F2 review).

    ``publish-increment`` asks this of the accepted Increment it is about to publish, fresh or on a
    staged retry, before it writes anything: an owner's decision made after acceptance must not be
    published past. A receipt that cannot be read refuses too, since nothing then shows the rows fresh.
    """
    from manifest_generation import resolution_agreement
    from manifest_generation.resolution_area import ResolutionAreaError
    from ogstores import increment

    try:
        inc = increment.get(bundle, number)
    except increment.IncrementError as exc:
        return [str(exc)]
    if not inc.is_open:
        return []
    drops = increment_drop_freshness(bundle, number)
    if not inc.adds_rows:
        return drops
    try:
        areas = resolution_agreement.resolution_areas(resolution_root)
    except (ResolutionAreaError, OSError) as exc:
        return [*drops, f"the resolution root cannot be read to find kept receipts: {exc}"]
    return [*drops, *(f"increment {increment.directory_name(number)}: {error}"
                      for error in stale_render(bundle, inc, areas, strict=True))]


def stale_render(bundle: Bundle, inc, areas, *, strict: bool = False) -> list[str]:
    """Each row of an open Increment whose reviewed decisions moved since it was rendered (``render_decisions``).

    Nothing to compare for a Store whose ``release.yaml`` names no receipt, as for the agreement.
    A receipt that cannot be read is the agreement's error, or, ``strict``, this check's own.
    """
    from manifest_generation import render_decisions, resolution_agreement
    from ogstores import increment

    snapshot = inc.document.get("source_snapshot")
    if not isinstance(snapshot, dict):
        return []
    try:
        if resolution_agreement.destination_receipt(bundle.release, areas=areas) is None:
            return []
        receipts = resolution_agreement.increment_receipts(snapshot, areas=areas)
        _, rows = inc.rows()
    except (resolution_agreement.AgreementError, increment.IncrementError) as exc:
        return [f"its receipts cannot be read to check its rows' reviewed decisions: {exc}"] if strict else []
    return render_decisions.stale_decisions(receipts, rows)


def check(bundle: Bundle) -> CheckResult:
    """Every Manifest Generation rule `bundle`'s analyses.tsv breaks."""
    # Imported here, as `ogstores.bundle` does, so importing this module does
    # not cost the release path opengwasdb's model.
    from opengwasdb.model import analyses as opengwasdb_analyses

    try:
        analyses_path = Path(bundle.analyses_path)
        if not analyses_path.is_file() or analyses_path.is_symlink():
            return CheckResult([f"analyses file is missing or a symbolic link: {analyses_path}"])
        table = record_files.read_with(opengwasdb_analyses.read_analyses, analyses_path)
    except Exception as exc:  # Diagnostic, never exceptional, like the contract.
        return CheckResult([f"failed to read analyses.tsv: {type(exc).__name__}: {exc}"])

    errors = [
        f"analyses.tsv is missing Manifest Generation required column: {column!r}"
        for column in REQUIRED_COLUMNS
        if column not in table.fieldnames
    ]
    if any(column in table.fieldnames for column in INFO_SCORE_COLUMNS):
        for row in table.rows:
            errors += _info_score_errors(row)
    if MAF_THRESHOLD_COLUMN in table.fieldnames:
        for row in table.rows:
            errors += _maf_threshold_errors(row)
    return CheckResult(errors)


def _info_score_errors(row: dict[str, str]) -> list[str]:
    """A literal NaN means no validated score evidence; zero is the explicit disabled filter.

    The threshold is a request, not a fact: it is coherent only alongside the
    complete per-Analysis declaration (`imputation_score_column`, kind and
    provenance), so a numeric threshold with a partial triple and a triple with
    no numeric threshold are both rejected (stores #175).
    """
    errors: list[str] = []
    analysis_id = row.get("analysis_id") or "<unknown analysis_id>"
    value = (row.get("info_score_threshold") or "").strip()
    declaration = {column: (row.get(column) or "").strip() for column in INFO_SCORE_COLUMNS[1:]}
    numeric = False
    if value and value != "NaN":
        try:
            number = Decimal(value)
        except InvalidOperation:
            number = Decimal("NaN")
        numeric = number.is_finite() and 0 <= number <= 1
    if not numeric and value != "NaN":
        errors.append(
            f"analysis {analysis_id!r} has info_score_threshold {value!r}; "
            "expected literal NaN or a number in [0,1]"
        )
    complete = all(declaration.values())
    if numeric and not complete:
        missing = [column for column, cell in declaration.items() if not cell]
        errors.append(
            f"analysis {analysis_id!r} has a numeric info_score_threshold "
            "but an incomplete imputation score declaration; missing " + ", ".join(missing)
        )
    if any(declaration.values()) and value in ("", "NaN"):
        errors.append(
            f"analysis {analysis_id!r} has an imputation score declaration "
            "but no numeric info_score_threshold"
        )
    if complete and declaration["imputation_score_kind"] not in INFO_SCORE_KINDS:
        errors.append(
            f"analysis {analysis_id!r} has invalid imputation_score_kind "
            f"{declaration['imputation_score_kind']!r}; expected one of {sorted(INFO_SCORE_KINDS)}"
        )
    return errors


def _maf_threshold_errors(row: dict[str, str]) -> list[str]:
    """Literal NaN, or a finite number in [0, 0.5] (stores #176).

    The column is a request, not a report of what was filtered, and its range is
    the whole truth checkable from the bundle alone.
    """
    analysis_id = row.get("analysis_id") or "<unknown analysis_id>"
    value = (row.get(MAF_THRESHOLD_COLUMN) or "").strip()
    if value == "NaN":
        return []
    try:
        number = Decimal(value) if value else Decimal("NaN")
    except InvalidOperation:
        number = Decimal("NaN")
    if number.is_finite() and 0 <= number <= Decimal("0.5"):
        return []
    return [f"analysis {analysis_id!r} has maf_threshold {value!r}; expected literal NaN or a number in [0,0.5]"]


__all__ = [
    "INFO_SCORE_COLUMNS",
    "INFO_SCORE_KINDS",
    "MAF_THRESHOLD_COLUMN",
    "REQUIRED_COLUMNS",
    "check",
    "check_with_contract",
    "receipt_checks_due",
    "resolution_root_exists",
]
