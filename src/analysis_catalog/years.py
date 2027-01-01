"""The year the Analysis Catalog shows for each Analysis, and what that year is (#424).

No Store or Release Bundle records a date, so three tables in ``resources/annotations/years/``
(`DIRECTORY`) do:

- ``publications.tsv``: the year PubMed gives each publication, by PubMed ID. `tools/fetch_publication_years.py`
  adds the IDs it lacks.
- ``studies.tsv``: the year the source's own record gives one study that has no PubMed ID.
- ``releases.tsv``: the year its source released a whole collection with no PubMed IDs, by Store and the
  start of its Analysis IDs, so a study added to the Store from elsewhere does not take that year.

An Analysis with a PubMed ID shows that paper's year or none: a paper the table lacks is a gap, not an
error, and never falls back to the other tables. Without one, its study's row comes before its release's.

A study row whose Analysis has gone, or a release row that fits no Analysis of its Store, is an error
(`Years.check`), and so is a row of a Store the registry does not hold (`Years.check_stores`). All files are optional, as is the directory. Stdlib only, and it never opens a Store.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

#: Where the tables are, under the repository root (the registry's parent).
DIRECTORY: Path = Path("resources") / "annotations" / "years"
PUBLICATIONS_FILE: str = "publications.tsv"
STUDIES_FILE: str = "studies.tsv"
RELEASES_FILE: str = "releases.tsv"

PUBLICATIONS_COLUMNS: tuple[str, ...] = ("publication_pmid", "year", "read_from", "read_on")
STUDIES_COLUMNS: tuple[str, ...] = ("store_id", "analysis_id", "year", "read_from", "read_on")
RELEASES_COLUMNS: tuple[str, ...] = ("store_id", "analysis_id_prefix", "year", "read_from", "read_on")

#: What an Analysis Catalog row's year is: its paper's, the one its source's record gives the study, or the
#: one its source released the collection in.
PUBLISHED: str = "published"
RECORDED: str = "recorded"
RELEASED: str = "released"

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_YEAR = re.compile(r"(19|20)[0-9]{2}")
_PMID = re.compile(r"[1-9][0-9]*")


class YearTableError(ValueError):
    """A year table that cannot be read, or a row that no longer fits its Store."""


@dataclass(frozen=True)
class Years:
    """The three tables."""

    publications: Mapping[str, int] = field(default_factory=dict)
    studies: Mapping[tuple[str, str], int] = field(default_factory=dict)
    releases: Mapping[tuple[str, str], int] = field(default_factory=dict)

    def year(self, store_id: str, analysis_id: str, pmid: str | None) -> tuple[int | None, str | None]:
        """The year to show and what it is (`PUBLISHED`, `RECORDED`, `RELEASED`), both None when not known."""
        if pmid is not None:
            found = self.publications.get(pmid)
            return (found, PUBLISHED) if found is not None else (None, None)
        found = self.studies.get((store_id, analysis_id))
        if found is not None:
            return found, RECORDED
        for (store, prefix), year in self.releases.items():
            if store == store_id and analysis_id.startswith(prefix):
                return year, RELEASED
        return None, None

    def check_stores(self, store_ids: Collection[str]) -> None:
        """Refuse a row of a Store that is not registered, which `check` would never be asked about."""
        unknown = sorted({store for store, _ in [*self.studies, *self.releases]} - set(store_ids))
        if unknown:
            raise YearTableError(f"{STUDIES_FILE} or {RELEASES_FILE} names {unknown}, which the registry does not hold")

    def check(self, store_id: str, analysis_ids: Collection[str]) -> None:
        """Refuse a row that no longer fits. ``analysis_ids`` is every admitted Analysis of the Store."""
        faults = [f"{STUDIES_FILE}: {analysis_id} is not in the Store"
                  for store, analysis_id in self.studies if store == store_id and analysis_id not in analysis_ids]
        faults += [f"{RELEASES_FILE}: no Analysis starts with {prefix!r}"
                   for store, prefix in self.releases
                   if store == store_id and not any(a.startswith(prefix) for a in analysis_ids)]
        if faults:
            more = f"; and {len(faults) - 5} more" if len(faults) > 5 else ""
            raise YearTableError(f"{store_id}: " + "; ".join(faults[:5]) + more)


def directory(repo_root: Path | str) -> Path:
    return Path(repo_root) / DIRECTORY


def directory_of_registry(registry: Path | str) -> Path:
    """The tables of the repository whose ``stores/`` is ``registry``."""
    return directory(Path(registry).parent)


def _rows(path: Path, columns: Sequence[str]) -> dict[tuple[str, ...], int]:
    """A table's years by the columns before ``year``, which are its key."""
    if not path.exists():
        return {}
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise YearTableError(f"cannot read {path}: {exc}") from exc
    if lines[-1] == "":
        lines.pop()
    if not lines or lines[0].split("\t") != list(columns):
        raise YearTableError(f"{path}: the header must be exactly {list(columns)}")
    found: dict[tuple[str, ...], int] = {}
    for number, line in enumerate(lines[1:], 2):
        cells = line.split("\t")
        if len(cells) != len(columns):
            raise YearTableError(f"{path} line {number}: {len(cells)} cells, not {len(columns)}")
        row = dict(zip(columns, cells))
        if any(not cell or cell != cell.strip() for cell in cells):
            raise YearTableError(f"{path} line {number}: a blank cell or one with outer spaces")
        if not _YEAR.fullmatch(row["year"]):
            raise YearTableError(f"{path} line {number}: {row['year']!r} is not a year")
        if not _DATE.fullmatch(row["read_on"]):
            raise YearTableError(f"{path} line {number}: read_on {row['read_on']!r} is not a date")
        if "publication_pmid" in row and not _PMID.fullmatch(row["publication_pmid"]):
            raise YearTableError(f"{path} line {number}: {row['publication_pmid']!r} is not a PubMed ID")
        key = tuple(cells[:columns.index("year")])
        if key in found:
            raise YearTableError(f"{path}: {' '.join(key)} is listed twice")
        found[key] = int(row["year"])
    return found


def load(directory_path: Path | str) -> Years:
    root = Path(directory_path)
    known = (PUBLICATIONS_FILE, STUDIES_FILE, RELEASES_FILE)
    stray = sorted(p.name for p in root.glob("*.tsv") if p.name not in known)
    if stray:
        raise YearTableError(f"{root}: {stray} is not a year table")
    releases = _rows(root / RELEASES_FILE, RELEASES_COLUMNS)
    for store, prefix in releases:
        for other_store, other in releases:
            if store == other_store and prefix != other and other.startswith(prefix):
                raise YearTableError(f"{root / RELEASES_FILE}: {store}'s {prefix!r} and {other!r} overlap")
    return Years(
        {key[0]: year for key, year in _rows(root / PUBLICATIONS_FILE, PUBLICATIONS_COLUMNS).items()},
        {(key[0], key[1]): year for key, year in _rows(root / STUDIES_FILE, STUDIES_COLUMNS).items()},
        {(key[0], key[1]): year for key, year in releases.items()},
    )
