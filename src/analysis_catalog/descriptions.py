"""Reviewed descriptions of published Analyses, which the Analysis Catalog shows before a Store carries them.

Two tables in ``resources/annotations/descriptions/`` (`DIRECTORY`), each keyed by Store and Analysis:

- ``labels.tsv``: a clearer label for an Analysis whose published one leaves out its sex, an adjustment or
  who was studied (opengwas/opengwasdb-stores#698). ``replaces`` is the published label it was written for.
- ``ancestry.tsv``: the ancestry groups the source records for a study that is not of its Assigned Ancestry
  alone, and the share of its participants recorded as that ancestry, blank where the source does not say
  (#696). People whose ancestry was not reported count in the total, so the share is the least it can be.

A row is a statement about one published Analysis, so one that no longer fits it is an error and never
skipped (`Descriptions.check`): the Analysis is gone, its label is neither the old one nor the new one, or
its Assigned Ancestry has changed. A label the bundle already carries is no error: a correction has caught up.

Both files are optional, as is the directory: with neither, the Catalog shows what the bundles say.
Stdlib only, and it never opens a Store.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

#: Where the tables are, under the repository root (the registry's parent).
DIRECTORY: Path = Path("resources") / "annotations" / "descriptions"
LABELS_FILE: str = "labels.tsv"
ANCESTRY_FILE: str = "ancestry.tsv"

LABELS_COLUMNS: tuple[str, ...] = ("store_id", "analysis_id", "replaces", "analysis_label", "read_from", "read_on")
ANCESTRY_COLUMNS: tuple[str, ...] = (
    "store_id", "analysis_id", "assigned_ancestry", "ancestry_groups", "assigned_ancestry_share", "read_from",
    "read_on",
)

#: Where an Analysis Catalog row's label came from.
FROM_BUNDLE: str = "analyses.tsv"
FROM_TABLE: str = "description_table"

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DescriptionTableError(ValueError):
    """A description table that cannot be read, or a row that no longer fits its Analysis."""


@dataclass(frozen=True)
class Label:
    replaces: str
    analysis_label: str


@dataclass(frozen=True)
class Ancestry:
    assigned_ancestry: str
    groups: str
    #: Of all participants the source counts, None where it does not say.
    share: float | None


@dataclass(frozen=True)
class Descriptions:
    """Both tables, by (store_id, analysis_id)."""

    labels: Mapping[tuple[str, str], Label] = field(default_factory=dict)
    ancestry: Mapping[tuple[str, str], Ancestry] = field(default_factory=dict)

    def label(self, store_id: str, analysis_id: str, published: str | None) -> tuple[str | None, str | None]:
        """The label to show and where it came from (`FROM_BUNDLE`, `FROM_TABLE`), None with no label."""
        row = self.labels.get((store_id, analysis_id))
        if row is not None and published == row.replaces:
            return row.analysis_label, FROM_TABLE
        return published, FROM_BUNDLE if published is not None else None

    def check(self, store_id: str, published: Mapping[str, tuple[str | None, str | None]]) -> None:
        """Refuse a row that no longer fits. ``published`` is every admitted Analysis of the Store: its
        label (the source label where it has none) and its Assigned Ancestry, by analysis_id."""
        faults = []
        for (store, analysis_id), row in self.labels.items():
            if store != store_id:
                continue
            if analysis_id not in published:
                faults.append(f"{LABELS_FILE}: {analysis_id} is not in the Store")
            elif published[analysis_id][0] not in (row.replaces, row.analysis_label):
                faults.append(f"{LABELS_FILE}: {analysis_id}'s label is {published[analysis_id][0]!r}, "
                              f"not {row.replaces!r}")
        for (store, analysis_id), mixture in self.ancestry.items():
            if store != store_id:
                continue
            if analysis_id not in published:
                faults.append(f"{ANCESTRY_FILE}: {analysis_id} is not in the Store")
            elif published[analysis_id][1] != mixture.assigned_ancestry:
                faults.append(f"{ANCESTRY_FILE}: {analysis_id}'s Assigned Ancestry is "
                              f"{published[analysis_id][1]!r}, not {mixture.assigned_ancestry!r}")
        if faults:
            more = f"; and {len(faults) - 5} more" if len(faults) > 5 else ""
            raise DescriptionTableError(f"{store_id}: " + "; ".join(faults[:5]) + more)


def directory(repo_root: Path | str) -> Path:
    return Path(repo_root) / DIRECTORY


def directory_of_registry(registry: Path | str) -> Path:
    """The tables of the repository whose ``stores/`` is ``registry``."""
    return directory(Path(registry).parent)


def _rows(path: Path, columns: Sequence[str], optional: frozenset[str] = frozenset()) -> dict[tuple[str, str], dict[str, str]]:
    if not path.exists():
        return {}
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise DescriptionTableError(f"cannot read {path}: {exc}") from exc
    if lines[-1] == "":
        lines.pop()
    if not lines or lines[0].split("\t") != list(columns):
        raise DescriptionTableError(f"{path}: the header must be exactly {list(columns)}")
    found: dict[tuple[str, str], dict[str, str]] = {}
    for number, line in enumerate(lines[1:], 2):
        cells = line.split("\t")
        if len(cells) != len(columns):
            raise DescriptionTableError(f"{path} line {number}: {len(cells)} cells, not {len(columns)}")
        row = dict(zip(columns, cells))
        blank = [c for c in columns if c not in optional and not row[c]]
        if blank or any(cell != cell.strip() for cell in cells):
            raise DescriptionTableError(f"{path} line {number}: blank {blank} or a cell with outer spaces")
        if not _DATE.match(row["read_on"]):
            raise DescriptionTableError(f"{path} line {number}: read_on {row['read_on']!r} is not a date")
        key = (row["store_id"], row["analysis_id"])
        if key in found:
            raise DescriptionTableError(f"{path}: {key[0]} {key[1]} is listed twice")
        found[key] = row
    return found


def _share(path: Path, key: tuple[str, str], cell: str) -> float | None:
    if not cell:
        return None
    try:
        share = float(cell)
    except ValueError:
        share = -1.0
    # 0 and 1 are not mixtures of the Assigned Ancestry with another: a share not known is blank.
    if not 0 < share < 1:
        raise DescriptionTableError(f"{path}: {key[1]}'s share {cell!r} is not between 0 and 1; blank means not known")
    return share


def load(directory_path: Path | str) -> Descriptions:
    root = Path(directory_path)
    stray = sorted(p.name for p in root.glob("*.tsv") if p.name not in (LABELS_FILE, ANCESTRY_FILE))
    if stray:
        raise DescriptionTableError(f"{root}: {stray} is not a description table")
    labels = {}
    for key, row in _rows(root / LABELS_FILE, LABELS_COLUMNS).items():
        if row["replaces"] == row["analysis_label"]:
            raise DescriptionTableError(f"{root / LABELS_FILE}: {key[1]}'s label replaces itself")
        labels[key] = Label(row["replaces"], row["analysis_label"])
    path = root / ANCESTRY_FILE
    ancestry = {
        key: Ancestry(row["assigned_ancestry"], row["ancestry_groups"],
                      _share(path, key, row["assigned_ancestry_share"]))
        for key, row in _rows(path, ANCESTRY_COLUMNS, frozenset({"assigned_ancestry_share"})).items()
    }
    return Descriptions(labels, ancestry)
