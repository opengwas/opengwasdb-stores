"""A same-ID correction, rehearsed in memory only (ADR 0045, 17 December amendment; #626).

An Increment Bundle may declare ``corrections``: each names an admitted
Analysis whose active row and per-Analysis sidecars the increment replaces
under its existing public id. This module is the first slice of #626. It
checks such a declaration against the owner's conditions and folds it, in
memory, through the one pure fold (`ogstores.increment.fold`). It writes
nothing, and nothing publishes what it returns: `increment.check`, and so
`bundle-check`, the amendment check and the increment route, refuse every
declared correction until the publication stage (#627) and the engine's
proof (opengwas/opengwasdb#596) are implemented and verified.

It never opens a Store (ADR 0023).
"""

from __future__ import annotations

from ogstores import increment
from ogstores.bundle import Bundle


#: The column a reviewed sample-size-column exclusion fills (#618, opengwasdb ADR 0117): the
#: durable, per-ID reason a build stores no per-variant N for the Analysis.
SAMPLE_SIZE_EXCLUSION_COLUMN: str = "sample_size_column_exclusion_reason"

#: The outcomes a correction may declare, and the `analyses.tsv` columns each may change besides
#: `analysis_index`, which every fold renumbers (ADR 0045, 17 December amendment).
OUTCOMES: dict[str, frozenset[str]] = {
    # The same Analysis, its imputation corrected: its row is unchanged; its data and evidence are not.
    "imputation_corrected": frozenset(),
    # OGS-00011's study-count N: the ID is kept and its N excluded, with a durable reviewed reason.
    "study_count_n_excluded": frozenset({SAMPLE_SIZE_EXCLUSION_COLUMN}),
}
#: Outcomes the correction route never carries, and where each goes instead.
REFUSED_OUTCOMES: dict[str, str] = {
    "material_change": "a change of source, Trait, selection or Build Recipe takes a new Store ID (ADR 0004)",
    "defect_removal": "a defect removal is ADR 0045 §2's drop, with a Release Erratum",
}


class CorrectionRefused(increment.IncrementError):
    """A declared correction that may not be folded as declared."""


def contract_errors(b: Bundle) -> list[str]:
    """ADR 0045 §4's contract over `b`'s increments, every declared correction rehearsed rather than refused.

    The ids an increment declares it corrects are spared §2's refusal of an id
    already held; every other rule of `increment.check` holds. Never a
    publication check: `increment.check` still refuses each declared correction.
    """
    increments, problems = increment.scan(b)
    if problems:
        return problems
    declared = {inc.number: frozenset(inc.correction_ids) for inc in increments if inc.declares_correction}
    return increment._contract_errors(b, corrections=declared)


def errors(b: Bundle, number: int) -> list[str]:
    """Why increment `number`'s declared correction may not be rehearsed; empty when it may."""
    found = contract_errors(b)
    inc = increment.get(b, number)
    where = f"increment {increment.directory_name(number)}"
    if not inc.declares_correction:
        found.append(f"{where} declares no correction")
    if not inc.is_open:
        found.append(f"{where} is {inc.status!r}; only an open increment is rehearsed")
    value = inc.document.get(increment.CORRECTIONS_KEY)
    if inc.declares_correction and (
        not isinstance(value, list) or not all(isinstance(c, dict) for c in value)
    ):
        found.append(f"{where}: `corrections` must be a list of {{analysis_id, outcome, reason}}")
    seen: set[str] = set()
    for analysis_id in inc.correction_ids:
        if analysis_id in seen:
            found.append(f"{where} declares a correction of {analysis_id!r} twice")
        seen.add(analysis_id)
    header, rows = increment._read_table(b.analyses_path)
    bundle_rows = [dict(zip(header, r)) for r in rows]
    admitted = {
        r.get("analysis_id", ""): r for i, r in enumerate(bundle_rows) if not increment._excluded(r, i)
    }
    replacements = {r.get("analysis_id", ""): r for r in inc.rows()[1]}
    for declared in inc.corrections:
        analysis_id, outcome = str(declared.get("analysis_id")), declared.get("outcome")
        current, replacement = admitted.get(analysis_id), replacements.get(analysis_id)
        reason = declared.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            found.append(f"{where}: correction {analysis_id!r} has no reviewed reason")
        if outcome in REFUSED_OUTCOMES:
            found.append(f"{where}: correction {analysis_id!r} is a {outcome}: {REFUSED_OUTCOMES[outcome]}")
            continue
        if outcome not in OUTCOMES:
            found.append(f"{where}: correction {analysis_id!r} has outcome {outcome!r}, not one of {sorted(OUTCOMES)}")
            continue
        if current is None:
            found.append(
                f"{where}: correction {analysis_id!r} is not an admitted Analysis of the bundle; a correction "
                "replaces one under its own id, and never adds or re-admits one"
            )
            continue
        if replacement is None:
            found.append(f"{where}: correction {analysis_id!r} carries no replacement row")
            continue
        if increment._excluded(replacement, 0):
            found.append(
                f"{where}: correction {analysis_id!r} would exclude it: a removal is ADR 0045 §2's drop, with a "
                "Release Erratum for a defect"
            )
            continue
        found += _row_errors(where, analysis_id, outcome, header, current, replacement)
    return found


def _row_errors(where: str, analysis_id: str, outcome: str, header: list[str], current: dict[str, str],
                replacement: dict[str, str]) -> list[str]:
    """A replacement row changes only what its outcome may: anything else is a material change."""
    found: list[str] = []
    permitted = OUTCOMES[outcome]
    for column in header:
        if column != "analysis_index" and column not in permitted and current.get(column) != replacement.get(column):
            found.append(
                f"{where}: correction {analysis_id!r} ({outcome}) changes {column}: "
                f"{REFUSED_OUTCOMES['material_change']}"
            )
    if outcome == "study_count_n_excluded":
        if SAMPLE_SIZE_EXCLUSION_COLUMN not in header:
            found.append(
                f"{where}: correction {analysis_id!r}: the bundle has no {SAMPLE_SIZE_EXCLUSION_COLUMN} column, so "
                "its study-count N cannot be excluded with a durable reason"
            )
        elif not (replacement.get(SAMPLE_SIZE_EXCLUSION_COLUMN) or "").strip():
            found.append(
                f"{where}: correction {analysis_id!r}: study-count N remains; its row needs a reviewed "
                f"{SAMPLE_SIZE_EXCLUSION_COLUMN}"
            )
    return found


def rehearse(b: Bundle, number: int) -> dict[str, str]:
    """The bundle files increment `number`'s declared correction would fold into; nothing is written.

    Raises `CorrectionRefused` naming every condition it fails.
    """
    found = errors(b, number)
    if found:
        raise CorrectionRefused(f"{b.store_id}: " + "; ".join(dict.fromkeys(found)))
    return increment.fold(b, number, replacing=increment.get(b, number).correction_ids)


__all__ = ["OUTCOMES", "REFUSED_OUTCOMES", "SAMPLE_SIZE_EXCLUSION_COLUMN", "CorrectionRefused", "contract_errors", "errors", "rehearse"]
