"""Each study's licence, one table per Source Collection (#647).

The owner decided on 27 December 2026 to keep every study and record every
licence and ambiguity, because there will be a version of a Store that is safe
for commercial use (opengwas/opengwasdb-stores#647). Until then every GWAS
Catalog row said ``EBI GWAS Catalog terms of use``, which is wrong for most.

The tables live in ``resources/annotations/licences/`` (`DIRECTORY`):

- ``terms.tsv``: one row per licence identifier, with its URL, what it says of
  commercial use and of ``share_adaptations`` (`VALUES`), where it was read,
  when, and the text relied on. ``share_adaptations`` is permission to *share*
  material adapted from the data (a harmonised copy is one), not to make it: CC
  BY-NC-ND 4.0 lets anyone make adaptations for private, non-commercial use and
  share none (its §2(a)(1)(B)), so it is ``no`` there. A licence that does not settle a question is ``unclear``:
  nothing here decides what a licence does not say.
- ``collections.tsv``: one row per Source Collection with a table, and the
  collection-wide text its release configs wrote before the table existed (its
  ``blanket_license``), which the Analysis Catalog replaces from the table.
- ``<source_collection_id>.tsv``: one row per study, keyed by the source's id
  (`STUDY_COLUMNS`). Its ``commercial_use`` and ``share_adaptations`` are its licence's.
- ``author-deposits.tsv`` (`DEPOSITS_FILE`, optional): the same columns, for a study
  whose authors deposited the same data elsewhere under a licence they state. Its row
  takes the place of the study's row in its collection's table, which stays as read:
  a refresh of that table never touches it.

Generation writes ``license`` from the table, and refuses a study with no row
(``source_collection.licences``). The Analysis Catalog shows, for every row,
the licence and its commercial use, and says whether they came from the
Store's own cell or from the table (`resolve`). ``python3 -m ogstores.licences``
lists what a commercial-safe Store would leave out (`left_out`).

Stdlib only, and it never opens a Store: the Analysis Catalog imports it.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

#: Where the tables are, under the repository root (the registry's parent).
DIRECTORY: Path = Path("resources") / "annotations" / "licences"
TERMS_FILE: str = "terms.tsv"
COLLECTIONS_FILE: str = "collections.tsv"
#: Studies whose authors deposited the same data under a stated licence. A row here is the study's
#: licence, in place of its collection's row, which must exist.
DEPOSITS_FILE: str = "author-deposits.tsv"

#: What a licence says of a use: it allows it, it forbids it, or it does not settle it.
VALUES: tuple[str, ...] = ("yes", "no", "unclear")

TERMS_COLUMNS: tuple[str, ...] = (
    "licence", "name", "url", "commercial_use", "share_adaptations", "read_from", "read_on", "quote",
)
COLLECTIONS_COLUMNS: tuple[str, ...] = ("source_collection_id", "blanket_license", "note")
#: One study's row. ``evidence_sha256`` is the sha256 of the file the licence was read
#: from when that is a file beside the data (a README), so a refresh can tell it changed.
STUDY_COLUMNS: tuple[str, ...] = (
    "analysis_id", "licence", "licence_url", "read_from", "read_on", "commercial_use", "share_adaptations",
    "evidence_sha256", "note",
)

#: Where an Analysis Catalog row's licence came from.
FROM_STORE: str = "analyses.tsv"
FROM_TABLE: str = "licence_table"
SOURCES: tuple[str, ...] = (FROM_STORE, FROM_TABLE)

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class LicenceTableError(ValueError):
    """A licence table that cannot be read as the contract above says."""


@dataclass(frozen=True)
class Terms:
    licence: str
    name: str
    url: str
    commercial_use: str
    share_adaptations: str
    read_from: str
    read_on: str
    quote: str


@dataclass(frozen=True)
class StudyLicence:
    analysis_id: str
    licence: str
    licence_url: str
    read_from: str
    read_on: str
    commercial_use: str
    share_adaptations: str
    evidence_sha256: str
    note: str

    def cells(self) -> list[str]:
        return [getattr(self, column) for column in STUDY_COLUMNS]


@dataclass(frozen=True)
class Resolved:
    """What the Analysis Catalog shows for one row, and where it came from (`SOURCES`)."""

    license: str | None
    commercial_use: str | None
    source: str | None


def directory(repo_root: Path | str) -> Path:
    return Path(repo_root) / DIRECTORY


def directory_of_registry(registry: Path | str) -> Path:
    """The tables of the repository whose ``stores/`` is ``registry``."""
    return directory(Path(registry).parent)


def _rows(path: Path, columns: Sequence[str]) -> list[dict[str, str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LicenceTableError(f"cannot read {path}: {exc}") from exc
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0].split("\t") != list(columns):
        raise LicenceTableError(f"{path}: the header must be exactly {list(columns)}")
    rows = []
    for number, line in enumerate(lines[1:], 2):
        cells = line.split("\t")
        if len(cells) != len(columns):
            raise LicenceTableError(f"{path} line {number}: {len(cells)} cells, not {len(columns)}")
        rows.append(dict(zip(columns, cells)))
    return rows


def _check_value(path: Path, key: str, column: str, value: str) -> None:
    if value not in VALUES:
        raise LicenceTableError(f"{path}: {key}'s {column} is {value!r}, not one of {', '.join(VALUES)}")


def read_terms(path: Path | str) -> dict[str, Terms]:
    path = Path(path)
    found: dict[str, Terms] = {}
    for row in _rows(path, TERMS_COLUMNS):
        key = row["licence"]
        if not key or key in found:
            raise LicenceTableError(f"{path}: licence {key!r} is blank or listed twice")
        for column in ("commercial_use", "share_adaptations"):
            _check_value(path, key, column, row[column])
        if not _DATE.match(row["read_on"]) or not row["quote"].strip() or not row["read_from"].strip():
            raise LicenceTableError(f"{path}: {key} needs a read_on date, where it was read and the text quoted")
        found[key] = Terms(**row)
    return found


def read_study_table(path: Path | str, terms: Mapping[str, Terms]) -> dict[str, StudyLicence]:
    """One collection's rows by study id; each row's licence must be in ``terms`` and agree with it."""
    path = Path(path)
    found: dict[str, StudyLicence] = {}
    for row in _rows(path, STUDY_COLUMNS):
        key = row["analysis_id"]
        if not key or key in found:
            raise LicenceTableError(f"{path}: study {key!r} is blank or listed twice")
        known = terms.get(row["licence"])
        if known is None:
            raise LicenceTableError(f"{path}: {key}'s licence {row['licence']!r} is not in {TERMS_FILE}")
        for column in ("commercial_use", "share_adaptations"):
            _check_value(path, key, column, row[column])
            if row[column] != getattr(known, column):
                raise LicenceTableError(
                    f"{path}: {key}'s {column} is {row[column]!r}, but {TERMS_FILE} says "
                    f"{getattr(known, column)!r} for {known.licence}")
        if not _DATE.match(row["read_on"]) or not row["read_from"]:
            raise LicenceTableError(f"{path}: {key} needs where it was read and a read_on date")
        if row["evidence_sha256"] and not _SHA256.match(row["evidence_sha256"]):
            raise LicenceTableError(f"{path}: {key}'s evidence_sha256 is not a sha256")
        found[key] = StudyLicence(**row)
    return found


def write_study_table(path: Path | str, rows: Iterable[StudyLicence]) -> None:
    """Write a collection's table, sorted by study id, through a temporary file and a rename."""
    path = Path(path)
    ordered = sorted(rows, key=lambda r: r.analysis_id)
    for row in ordered:
        if any("\t" in cell or "\n" in cell for cell in row.cells()):
            raise LicenceTableError(f"{row.analysis_id}: a cell holds a tab or a newline")
    text = "".join("\t".join(cells) + "\n" for cells in [list(STUDY_COLUMNS), *(r.cells() for r in ordered)])
    partial = path.with_name(path.name + ".partial")
    partial.write_text(text, encoding="utf-8")
    partial.replace(path)


@dataclass(frozen=True)
class Tables:
    """Every collection's table: one lookup by study id, and each collection's blanket text."""

    terms: Mapping[str, Terms]
    studies: Mapping[str, tuple[str, StudyLicence]]
    blankets: Mapping[str, str]
    files: tuple[Path, ...]
    #: The directory they were read from.
    root: Path = Path(".")
    #: The collection's own row of each study `DEPOSITS_FILE` replaces in ``studies``.
    replaced: Mapping[str, StudyLicence] = field(default_factory=dict)

    def study(self, study_id: str) -> StudyLicence | None:
        found = self.studies.get(study_id)
        return found[1] if found else None

    def resolve(self, cell: str | None, study_id: str | None) -> Resolved:
        """The licence an Analysis Catalog row shows, its commercial use, and where both came from.

        A cell that is its collection's blanket text gives way to the study's row, and so does a
        cell holding the licence its collection's table gives a study whose authors' deposit
        states another (`DEPOSITS_FILE`): it was written before the deposit was read. A cell that
        is already the row's licence is the Store's own, with the row's commercial use. Any other
        cell is shown as it is, with no commercial use: the table does not describe it.
        """
        text = (cell or "").strip() or None
        found = self.studies.get((study_id or "").strip())
        if found is None:
            return Resolved(text, None, FROM_STORE if text else None)
        collection, row = found
        if text == row.licence:
            return Resolved(text, row.commercial_use, FROM_STORE)
        replaced = self.replaced.get(row.analysis_id)
        if text is None or text == self.blankets.get(collection) or (replaced and text == replaced.licence):
            return Resolved(row.licence, row.commercial_use, FROM_TABLE)
        return Resolved(text, None, FROM_STORE)


def load(directory_path: Path | str) -> Tables:
    """Read every table under ``directory_path``. A missing directory, or one with no collection,
    no licence or a collection's table with no study, is a `LicenceTableError` naming it: no tables
    must never read as no licence (#647)."""
    root = Path(directory_path)
    if not root.is_dir():
        raise LicenceTableError(f"{root}: there are no licence tables (no such directory)")
    terms = read_terms(root / TERMS_FILE)
    collections = _rows(root / COLLECTIONS_FILE, COLLECTIONS_COLUMNS)
    if not terms:
        raise LicenceTableError(f"{root / TERMS_FILE}: it lists no licence")
    if not collections:
        raise LicenceTableError(f"{root / COLLECTIONS_FILE}: it lists no Source Collection")
    studies: dict[str, tuple[str, StudyLicence]] = {}
    blankets: dict[str, str] = {}
    files = [root / TERMS_FILE, root / COLLECTIONS_FILE]
    for entry in collections:
        collection = entry["source_collection_id"]
        if not collection or collection in blankets:
            raise LicenceTableError(f"{root / COLLECTIONS_FILE}: {collection!r} is blank or listed twice")
        blankets[collection] = entry["blanket_license"]
        path = root / f"{collection}.tsv"
        files.append(path)
        rows = read_study_table(path, terms)
        if not rows:
            raise LicenceTableError(f"{path}: it lists no study")
        for study_id, row in rows.items():
            if study_id in studies:
                raise LicenceTableError(f"{study_id} is in both {studies[study_id][0]}'s table and {collection}'s")
            studies[study_id] = (collection, row)
    replaced: dict[str, StudyLicence] = {}
    if (root / DEPOSITS_FILE).exists():
        files.append(root / DEPOSITS_FILE)
        for study_id, row in read_study_table(root / DEPOSITS_FILE, terms).items():
            if study_id not in studies:
                raise LicenceTableError(f"{root / DEPOSITS_FILE}: {study_id} has no row in any collection's table")
            collection, replaced[study_id] = studies[study_id]
            studies[study_id] = (collection, row)
    listed = {f"{c}.tsv" for c in blankets} | {TERMS_FILE, COLLECTIONS_FILE, DEPOSITS_FILE}
    stray = sorted(p.name for p in root.glob("*.tsv") if p.name not in listed)
    if stray:
        raise LicenceTableError(f"{root}: {stray} not named in {COLLECTIONS_FILE}")
    return Tables(terms, studies, blankets, tuple(files), root, replaced)


def committed_licences(table: Path | str) -> dict[str, set[str]]:
    """Every licence each study's row has held in the committed revisions of ``table``, from its git
    checkout; ``{}`` outside one. A refresh that changed a study's licence leaves the old one here,
    which a published row may still hold (`replacement_may_change`)."""
    import subprocess

    path = Path(table).resolve()
    try:
        top = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
                             check=True, capture_output=True, text=True).stdout.strip()
        relative = path.relative_to(Path(top).resolve()).as_posix()
        revisions = subprocess.run(["git", "-C", top, "log", "--format=%H", "--", relative],
                                   check=True, capture_output=True, text=True).stdout.split()
    except (subprocess.CalledProcessError, OSError, ValueError):
        return {}
    key = (path, tuple(revisions))
    if key in _COMMITTED:
        return _COMMITTED[key]
    held: dict[str, set[str]] = {}
    for revision in revisions:
        text = subprocess.run(["git", "-C", top, "show", f"{revision}:{relative}"],
                              check=True, capture_output=True, text=True).stdout
        for row in csv.DictReader(text.splitlines(), delimiter="\t"):
            if row.get("analysis_id") and row.get("licence"):
                held.setdefault(row["analysis_id"], set()).add(row["licence"])
    _COMMITTED[key] = held
    return held


_COMMITTED: dict[tuple[Path, tuple[str, ...]], dict[str, set[str]]] = {}


def replacement_refusal(tables: Tables, study_id: str, old: str, new: str) -> str | None:
    """Why a replacement of ``study_id`` may not change its ``license`` cell from ``old`` to ``new``;
    None when it may.

    Only to the licence its collection's table gives the study, and only from that collection's
    old blanket text or a licence an earlier committed revision of the same table gave it: the
    row was wrong, the study is the same (ADR 0046 §11, the orchestrator's ruling of 28 December
    2026 carrying out the owner's decision on #647 to record every study's licence)."""
    found = tables.studies.get(study_id)
    if found is None:
        return f"no licence table under {tables.root} has a row for {study_id}"
    collection, row = found
    table = tables.root / f"{collection}.tsv"
    if new != row.licence:
        given_by = tables.root / DEPOSITS_FILE if study_id in tables.replaced else table
        return f"{given_by} gives {study_id} {row.licence!r}"
    if old and old == tables.blankets.get(collection):
        return None
    if any(old in committed_licences(path).get(study_id, set()) for path in (table, tables.root / DEPOSITS_FILE)):
        return None
    return (f"{old!r} is neither {collection}'s blanket text {tables.blankets.get(collection)!r} nor a licence a "
            f"committed revision of {table} gave {study_id}")


def replacement_may_change(tables: Tables, study_id: str, old: str, new: str) -> bool:
    """Whether a replacement of ``study_id`` may change its ``license`` from ``old`` to ``new``."""
    return replacement_refusal(tables, study_id, old, new) is None


def licence_for(table: Path | str, study_id: str) -> StudyLicence | None:
    """``study_id``'s licence by one collection's table (its terms beside it), or ``None`` where that
    has no row for it. A row in the `DEPOSITS_FILE` beside the table takes its place."""
    path = Path(table)
    return _study_table(path.resolve()).get(study_id)


_CACHE: dict[Path, tuple[tuple[int, int], dict[str, StudyLicence]]] = {}


def _study_table(path: Path) -> dict[str, StudyLicence]:
    deposits = path.parent / DEPOSITS_FILE
    stamp = tuple(p.stat().st_mtime_ns if p.exists() else -1 for p in (path, deposits))
    held = _CACHE.get(path)
    if held is None or held[0] != stamp:
        terms = read_terms(path.parent / TERMS_FILE)
        rows = read_study_table(path, terms)
        if not rows:
            raise LicenceTableError(f"{path}: it lists no study")
        if deposits.exists():
            rows.update({s: row for s, row in read_study_table(deposits, terms).items() if s in rows})
        held = (stamp, rows)
        _CACHE[path] = held
    return held[1]


# -- what a commercial-safe Store would leave out ---------------------------------------------

LEFT_OUT_COLUMNS: tuple[str, ...] = (
    "store_id", "analysis_id", "source_analysis_id", "license", "license_source", "commercial_use", "reason",
)


def left_out(registry: Path | str, store_ids: Sequence[str] = ()) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Every admitted Analysis of each Store a commercial-safe copy would leave out, and a count per Store.

    An Analysis stays only where its licence says ``yes`` to commercial use. ``no``, ``unclear``
    and a licence no table describes all leave it out, each with its reason.
    """
    from ogstores import paths

    registry = Path(registry)
    tables = load(directory_of_registry(registry))
    wanted = list(store_ids) or sorted(
        p.name for p in registry.iterdir() if p.is_dir() and paths.is_valid_store_id(p.name))
    rows: list[dict[str, str]] = []
    summary: list[dict[str, str]] = []
    for store_id in wanted:
        admitted = admitted_rows(registry, store_id)
        counts: Counter[str] = Counter()
        for row in admitted:
            analysis_id = (row.get("analysis_id") or "").strip()
            study = (row.get("source_analysis_id") or "").strip() or analysis_id
            shown = tables.resolve(row.get("license"), study)
            if shown.commercial_use == "yes":
                counts["kept"] += 1
                continue
            reason = (f"commercial use {shown.commercial_use} under {shown.license}" if shown.commercial_use
                      else "no licence table describes its licence")
            counts[shown.commercial_use or "not_recorded"] += 1
            rows.append({
                "store_id": store_id, "analysis_id": analysis_id, "source_analysis_id": study,
                "license": shown.license or "", "license_source": shown.source or "",
                "commercial_use": shown.commercial_use or "", "reason": reason,
            })
        summary.append({"store_id": store_id, "admitted": str(len(admitted)), "kept": str(counts["kept"]),
                        "no": str(counts["no"]), "unclear": str(counts["unclear"]),
                        "not_recorded": str(counts["not_recorded"])})
    return rows, summary


def admitted_rows(registry: Path | str, store_id: str) -> list[Mapping[str, str]]:
    """The admitted rows of a Release Bundle's ``analyses.tsv``, admitted as the build decides.

    One read of the manifest: `bundle.admitted_rows`, the strict parse that admits them.
    """
    from ogstores import bundle as release_bundle

    return release_bundle.admitted_rows(release_bundle.load(store_id, registry_root=registry))


SUMMARY_COLUMNS: tuple[str, ...] = ("store_id", "admitted", "kept", "no", "unclear", "not_recorded")


def _write(rows: Sequence[Mapping[str, str]], columns: Sequence[str], out) -> None:
    writer = csv.writer(out, delimiter="\t", lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([row[c] for c in columns])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m ogstores.licences",
        description="List what a commercial-safe copy of each Store would leave out, from the licence tables "
                    "(resources/annotations/licences, #647). Reads Release Bundles only.",
    )
    parser.add_argument("store_ids", nargs="*", metavar="STORE_ID", help="Stores to list; default every registered one")
    parser.add_argument("--registry", type=Path, default=None, help="the registry (default: this checkout's stores/)")
    parser.add_argument("--summary", action="store_true", help="one line per Store: admitted, kept, and left out by reason")
    args = parser.parse_args(argv)
    from ogstores import paths

    registry = args.registry or paths.REPO_ROOT / "stores"
    try:
        rows, summary = left_out(registry, args.store_ids)
    except (LicenceTableError, OSError) as exc:
        print(f"licences: {exc}", file=sys.stderr)
        return 1
    if args.summary:
        _write(summary, SUMMARY_COLUMNS, sys.stdout)
    else:
        _write(rows, LEFT_OUT_COLUMNS, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
