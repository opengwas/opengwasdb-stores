"""An Increment's drops, from the owner's reviewed exclusions of published rows (ADR 0045 §2, #647).

``release_policy.reviewed_exclusions`` is the owner's list of Analyses that must not be in the
release, each with the review that decided it and why (#643). Generation excludes such an Analysis
when it renders it; an Analysis the Store has already published needs an Increment's drop instead.
So ``generate-candidate --increment`` drops each one the folded Store admits, with
``reviewed_exclusion: <reason> (<source>)`` as its reason, the words rendering gives an excluded
row. Every such drop removes a defect from a published release, so it is ``defect: true`` and
the Increment needs its Release Erratum.

``--drops`` narrows that to a reviewed table (``analysis_id``, ``reason``): every row must be a
reviewed exclusion of an admitted Analysis, with the exclusion's own reason. An excluded published
Analysis the table leaves out is reported, never passed over: on standard error, and in
``excluded-not-dropped.tsv`` beside the rendered increment.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

from manifest_generation.p_value_tests import ReviewedValue

DROPS_COLUMNS = ("analysis_id", "reason")
REPORT_COLUMNS = ("analysis_id", "reason", "source")
REPORT_FILE = "excluded-not-dropped.tsv"


class DropsError(ValueError):
    """The drops cannot be declared as given."""


@dataclass(frozen=True)
class Drops:
    """What the Increment drops, and the excluded published Analyses it keeps."""

    drops: tuple[dict[str, Any], ...]
    kept: tuple[tuple[str, ReviewedValue], ...]


def drop_reason(excluded: ReviewedValue) -> str:
    """A drop's reason: rendering's words for the same exclusion."""
    return f"reviewed_exclusion: {excluded.reason} ({excluded.value})"


def merged_exclusions(tables: Sequence[Mapping[str, ReviewedValue]]) -> dict[str, ReviewedValue]:
    """One set of reviewed exclusions from every release config the Increment reads; a disagreement refuses."""
    merged: dict[str, ReviewedValue] = {}
    for table in tables:
        for analysis_id, excluded in table.items():
            if merged.setdefault(analysis_id, excluded) != excluded:
                raise DropsError(f"{analysis_id}: two release configs give it different reviewed exclusions")
    return merged


def read_drops_table(path: Path) -> dict[str, str]:
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if tuple(reader.fieldnames or ()) != DROPS_COLUMNS:
            raise DropsError(f"--drops {path}: expected exactly the columns {', '.join(DROPS_COLUMNS)}")
        table: dict[str, str] = {}
        for number, row in enumerate(reader, 2):
            analysis_id, reason = (row["analysis_id"] or "").strip(), (row["reason"] or "").strip()
            if not analysis_id or not reason:
                raise DropsError(f"--drops {path}:{number}: analysis_id and reason must be non-empty")
            if analysis_id in table:
                raise DropsError(f"--drops {path}:{number}: {analysis_id} is listed twice")
            table[analysis_id] = reason
    return table


def reviewed_drops(
    exclusions: Mapping[str, ReviewedValue], admitted: Collection[str], table: Path | None = None,
) -> Drops:
    """The drops: every reviewed exclusion of an admitted Analysis, or exactly `table`'s, which must agree."""
    published = {a: e for a, e in sorted(exclusions.items()) if a in admitted}
    chosen = list(published)
    if table is not None:
        given = read_drops_table(table)
        problems = []
        for analysis_id, reason in given.items():
            if analysis_id not in exclusions:
                problems.append(f"{analysis_id} is not a reviewed exclusion")
            elif analysis_id not in published:
                problems.append(f"{analysis_id} is not admitted in the Store, so there is nothing to drop")
            elif reason != published[analysis_id].reason:
                problems.append(f"{analysis_id}'s reason is not its reviewed exclusion's, "
                                f"{published[analysis_id].reason!r}")
        if problems:
            raise DropsError(f"--drops {table} does not agree with release_policy.reviewed_exclusions: "
                             + "; ".join(problems[:10]))
        chosen = [a for a in published if a in given]
    return Drops(
        drops=tuple({"analysis_id": a, "reason": drop_reason(published[a]), "defect": True} for a in chosen),
        kept=tuple((a, e) for a, e in published.items() if a not in chosen),
    )


def write_report(drops: Drops, path: Path) -> None:
    """``excluded-not-dropped.tsv``: each excluded published Analysis the Increment keeps; removed when none."""
    if not drops.kept:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\t".join(REPORT_COLUMNS) + "\n" + "".join(
        f"{a}\t{e.reason}\t{e.value}\n" for a, e in drops.kept), encoding="utf-8")
