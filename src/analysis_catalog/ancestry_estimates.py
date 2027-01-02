"""The share of each ancestry group the Analysis Catalog shows for an Analysis (#424).

Ancestry assignment fits an Analysis's allele frequencies as a mixture of reference super-populations
(opengwasdb ADR 0028). These are that fit's proportions: shares of ancestry, not of participants, and not
what the source records of who took part (`analysis_catalog.descriptions`). Two places hold them:

- a Release Bundle's own ``sidecars/ancestry.tsv``, in its ``ancestry_prop_*`` columns;
- ``resources/annotations/ancestry/estimates.tsv`` (`DIRECTORY`), for a Store whose bundle has no sidecar.
  `tools/collect_ancestry_estimates.py` writes it from the resolution records its `release.yaml` names.

Only a fit that is sound is shown. ``gate_reason`` must be ``ok``, or ``margin`` or ``proportion``: those two
say that no group is dominant enough to assign, not that the fit is poor. A bundle's row is also left out when
its Assigned Ancestry is no longer the manifest's, as its proportions may then be of other data.

A Store in both places, and a table row whose Analysis has gone or has another Assigned Ancestry, are errors. Both files are optional.
Stdlib only, and it never opens a Store.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ogstores import bundle as release_bundle
from ogstores import record_files

#: Where the table is, under the repository root (the registry's parent).
DIRECTORY: Path = Path("resources") / "annotations" / "ancestry"
ESTIMATES_FILE: str = "estimates.tsv"
SIDECAR: Path = Path("sidecars") / "ancestry.tsv"

GROUPS: tuple[str, ...] = ("AFR", "AMR", "EAS", "EUR", "MID", "NAF", "SAS")
#: The Catalog's columns, by group: the names the Ancestry sidecar uses.
COLUMNS: tuple[str, ...] = tuple(f"ancestry_prop_{group}" for group in GROUPS)
ESTIMATES_COLUMNS: tuple[str, ...] = ("store_id", "analysis_id", "assigned_ancestry", "gate_reason", *COLUMNS)

#: The gate outcomes of a sound fit.
SOUND: frozenset[str] = frozenset({"ok", "margin", "proportion"})
#: How far from 1 a row's shares may total: the table's are rounded to four decimals.
TOLERANCE: float = 0.001

Shares = tuple[float, ...]


class AncestryEstimateError(ValueError):
    """A table or sidecar that cannot be read, or a row that no longer fits its Store."""


@dataclass(frozen=True)
class Estimates:
    """The table's rows, by Store and Analysis."""

    table: Mapping[str, Mapping[str, Shares]] = field(default_factory=dict)
    #: The Assigned Ancestry each row was written beside.
    assigned: Mapping[tuple[str, str], str | None] = field(default_factory=dict)

    def check_stores(self, store_ids: Collection[str]) -> None:
        """Refuse a row of a Store that is not registered, which `of_bundle` would never be asked about."""
        unknown = sorted(set(self.table) - set(store_ids))
        if unknown:
            raise AncestryEstimateError(f"{ESTIMATES_FILE} names {unknown}, which the registry does not hold")

    def of_bundle(self, store_id: str, directory: Path, assigned: Mapping[str, str | None]) -> Mapping[str, Shares]:
        """A Store's shares by Analysis. ``assigned`` is the Assigned Ancestry of every admitted Analysis."""
        listed = self.table.get(store_id)
        sidecar = record_files.stored(directory / SIDECAR)
        if listed is None:
            return _sidecar(sidecar, assigned) if sidecar.exists() else {}
        if sidecar.exists():
            raise AncestryEstimateError(f"{store_id} has rows in {ESTIMATES_FILE} and in its own {SIDECAR}")
        gone = sorted(set(listed) - set(assigned))
        if gone:
            raise AncestryEstimateError(f"{store_id}: {ESTIMATES_FILE} names {gone[:5]}, not in the Store ({len(gone)})")
        moved = sorted(a for a in listed if self.assigned.get((store_id, a)) != assigned[a])
        if moved:
            raise AncestryEstimateError(
                f"{store_id}: {ESTIMATES_FILE} has another Assigned Ancestry for {moved[:5]} ({len(moved)})")
        return listed


def directory(repo_root: Path | str) -> Path:
    return Path(repo_root) / DIRECTORY


def directory_of_registry(registry: Path | str) -> Path:
    """The table of the repository whose ``stores/`` is ``registry``."""
    return directory(Path(registry).parent)


def shares(cells: Mapping[str, str], where: str) -> Shares:
    """A row's seven shares, rounded as the Catalog holds them."""
    try:
        found = tuple(float(cells[column]) for column in COLUMNS)
    except ValueError as exc:
        raise AncestryEstimateError(f"{where}: {exc}") from exc
    if not all(0 <= share <= 1 + TOLERANCE for share in found) or abs(sum(found) - 1) > TOLERANCE:
        raise AncestryEstimateError(f"{where}: the shares {found} are not parts of 1")
    return tuple(min(1.0, round(share, 4)) for share in found)


def _table(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    try:
        header, body = release_bundle.read_sidecar_rows(path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AncestryEstimateError(f"cannot read {path}: {exc}") from exc
    if len(set(header)) != len(header):
        raise AncestryEstimateError(f"{path}: a column is named twice")
    return header, [dict(zip(header, row)) for row in body]


def _sidecar(path: Path, assigned: Mapping[str, str | None]) -> dict[str, Shares]:
    found: dict[str, Shares] = {}
    header, rows = _table(path)
    if not any(name.startswith("ancestry_prop_") for name in header):
        return {}  # An assignment that recorded no proportions.
    lacking = sorted({"analysis_id", "assigned_ancestry", "gate_reason", *COLUMNS} - set(header))
    if lacking:
        raise AncestryEstimateError(f"{path} has no column {lacking}")
    for row in rows:
        analysis_id = row["analysis_id"]
        if analysis_id not in assigned or row["gate_reason"] not in SOUND or not any(row[c] for c in COLUMNS):
            continue
        if (row["assigned_ancestry"] or None) != assigned[analysis_id]:
            continue
        if analysis_id in found:
            raise AncestryEstimateError(f"{path}: {analysis_id} is listed twice")
        found[analysis_id] = shares(row, f"{path} {analysis_id}")
    return found


def load(directory_path: Path | str) -> Estimates:
    root = Path(directory_path)
    stray = sorted(p.name for p in root.glob("*.tsv") if p.name != ESTIMATES_FILE)
    if stray:
        raise AncestryEstimateError(f"{root}: {stray} is not an ancestry estimate table")
    path = root / ESTIMATES_FILE
    if not path.exists():
        return Estimates()
    found: dict[str, dict[str, Shares]] = {}
    assigned: dict[tuple[str, str], str | None] = {}
    header, rows = _table(path)
    if tuple(header) != ESTIMATES_COLUMNS:
        raise AncestryEstimateError(f"{path}: the header must be exactly {list(ESTIMATES_COLUMNS)}")
    for row in rows:
        where = f"{path} {row['store_id']} {row['analysis_id']}"
        if row["gate_reason"] not in SOUND:
            raise AncestryEstimateError(f"{where}: gate_reason {row['gate_reason']!r} is not a sound fit's")
        store = found.setdefault(row["store_id"], {})
        if row["analysis_id"] in store:
            raise AncestryEstimateError(f"{where} is listed twice")
        store[row["analysis_id"]] = shares(row, where)
        assigned[row["store_id"], row["analysis_id"]] = row["assigned_ancestry"] or None
    return Estimates(found, assigned)
