"""The legacy OpenGWAS collection's inputs: a dated, checksummed snapshot, and reviewed rows (#647).

The legacy ``ieu-a``/``ieu-b`` studies OGS-00011's splice adds are curated by another session
in ``/data/opengwasdb/work/legacy-migration/``, which it keeps editing. The registry never reads
that directory directly. It reads a copy, taken by one command and committed beside the
collection's release config:

    pixi run opengwas-legacy snapshot

:func:`take_snapshot` copies :data:`INPUTS` into a directory and writes its ``inputs.meta.yaml``:
the day it was taken, and for each file its origin, sha256, size, row count and modification
time. ``opengwas-legacy refresh`` names that directory ``inputs/<digest>/`` by the copies'
checksums, so the copy is identified by its content, never its date. Everything downstream
(:func:`load_snapshot`) re-checks every copy against that record before it reads a row, so an
edited or partial copy is refused by name.

Reviewed rows -- effect direction, effect scale, Top Hits, exclusions, MAF floors, p-value
tests -- arrive in ``<legacy-migration>/reviewed-rows/`` as TSVs with exactly the columns of the
GWAS Catalog EUR Hybrid's tables. ``place-reviewed`` (:func:`place_reviewed_rows`) checks each
file's columns against :data:`REVIEWED_TABLES` and parses it with the release config's own
reader, refuses an Analysis the snapshot's splice list does not take, checks the folder's
``SHA256SUMS`` when there is one, and copies the files beside the release config, recording
each in ``reviewed-rows.meta.yaml``. A table it places replaces the earlier copy whole.
"""

from __future__ import annotations

import csv
import hashlib
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

from manifest_generation import REPO_ROOT
from manifest_generation.p_value_tests import (
    ANCESTRY_ADMISSION_COLUMNS,
    DIRECTION_CHECK_COLUMNS,
    EFFECT_SCALE_DECISION_COLUMNS,
    EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS,
    HITS_DECISION_COLUMNS,
    MAF_THRESHOLD_OVERRIDE_COLUMNS,
    P_VALUE_TEST_COLUMNS,
    REVIEWED_EXCLUSION_COLUMNS,
    SAMPLE_SIZE_CONFIRMATION_COLUMNS,
    SAMPLE_SIZE_OVERRIDE_COLUMNS,
    ReviewedTableError,
    read_ancestry_admissions,
    read_direction_checks,
    read_effect_scale_decisions,
    read_hits_decisions,
    read_maf_threshold_overrides,
    read_p_value_tests,
    read_reviewed_exclusions,
    read_sample_size_confirmations,
    read_sample_size_overrides,
)
from manifest_generation.source_inventory import InventoryError

#: The legacy collection's generator directory: its release config, inputs and reviewed tables.
GENERATOR_DIR: Path = REPO_ROOT / "resources" / "generators" / "opengwas-legacy-eur-hybrid"
#: The splice list's ``set`` names whose studies are legacy OpenGWAS's own; ``ebi`` is the GWAS Catalog's.
LEGACY_SETS: tuple[str, ...] = ("ieu", "bbj")
#: Where the data session keeps the curation.
DEFAULT_ORIGIN: Path = Path("/data/opengwasdb/work/legacy-migration")
#: Snapshot name -> path under the origin. The effect-scale screen is the data session's run
#: over every study on the splice list, at the file it will be built from.
INPUTS: Mapping[str, str] = {
    "splice-list.tsv": "splice-list.tsv",
    "pilot-20.tsv": "pilot-20.tsv",
    "ieu-ab-triage.tsv": "ieu-ab-triage.tsv",
    "ieu-ab-legacy-metadata.tsv": "ieu-ab-legacy-metadata.tsv",
    "ieu-b-papers.tsv": "ieu-b-papers.tsv",
    # The data session's screen of every study on the list, at the files it is built from now
    # (the refilled and repaired copies included).
    "effect-scale-screen.tsv": "reviewed-rows/legacy/effect-scale-screen.tsv",
    # The data session's reviewed PubMed IDs, which the metadata reader fills missing ones from.
    "pmids.tsv": "reviewed-rows/legacy/pmids.tsv",
}
SNAPSHOT_RECORD = "inputs.meta.yaml"
REVIEWED_RECORD = "reviewed-rows.meta.yaml"

def _read_sample_size_column_exclusions(path: Path) -> Mapping[str, Any]:
    # The release's own reader, imported here: candidate_workflow is the heavier module.
    from manifest_generation.candidate_workflow import read_sample_size_column_exclusions

    return read_sample_size_column_exclusions(path)


#: Reviewed table file name -> the columns it may add after its own, all of them, in order (#647).
OPTIONAL_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "effect-scale-decisions.tsv": EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS,
}
#: Reviewed table file name -> (its exact columns, the release config's reader of it).
REVIEWED_TABLES: Mapping[str, tuple[tuple[str, ...], Callable[[Path], Mapping[str, Any]]]] = {
    "direction-checks.tsv": (DIRECTION_CHECK_COLUMNS, read_direction_checks),
    "effect-scale-decisions.tsv": (EFFECT_SCALE_DECISION_COLUMNS, read_effect_scale_decisions),
    "hits-decisions.tsv": (HITS_DECISION_COLUMNS, read_hits_decisions),
    "reviewed-exclusions.tsv": (REVIEWED_EXCLUSION_COLUMNS, read_reviewed_exclusions),
    "maf-threshold-overrides.tsv": (MAF_THRESHOLD_OVERRIDE_COLUMNS, read_maf_threshold_overrides),
    "p-value-tests.tsv": (P_VALUE_TEST_COLUMNS, read_p_value_tests),
    "ancestry-admissions.tsv": (ANCESTRY_ADMISSION_COLUMNS, read_ancestry_admissions),
    # A recorded total that is wrong where the file is right, and a file whose own n is wrong (#647).
    "sample-size-overrides.tsv": (SAMPLE_SIZE_OVERRIDE_COLUMNS, read_sample_size_overrides),
    "sample-size-column-exclusions.tsv": (("analysis_id", "reason"), _read_sample_size_column_exclusions),
    # A flagged file's n and its total, looked at and both found right, for those bytes (#647).
    "sample-size-confirmations.tsv": (SAMPLE_SIZE_CONFIRMATION_COLUMNS, read_sample_size_confirmations),
}


class LegacyInputError(InventoryError):
    """A snapshot or a reviewed table that cannot be used as the collection's input."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def repository_path(path: Path) -> str:
    """`path` relative to the checkout when it is inside it, so a record names no checkout (#300)."""
    resolved = Path(path).resolve()
    return str(resolved.relative_to(REPO_ROOT)) if resolved.is_relative_to(REPO_ROOT) else str(resolved)


def read_rows(path: Path) -> tuple[tuple[str, ...], list[dict[str, str]]]:
    """A tab-separated file's header and rows, as written (no quoting, nothing trimmed)."""
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
        rows = list(reader)
        return tuple(reader.fieldnames or ()), rows


def take_snapshot(origin: Path, out_dir: Path, *, today: date | None = None,
                  sources: Mapping[str, Path] | None = None) -> Path:
    """Copy :data:`INPUTS` from `origin` into `out_dir` and record them; return the record's path.

    ``sources`` names an input's file elsewhere, in place of its path under `origin` (``refresh
    --screen``: a screen the data session has not placed yet); its origin is recorded as given.
    Every input must exist. The copies replace the previous snapshot whole: a file that left
    :data:`INPUTS` is removed, so the directory holds exactly what its record names.
    """
    origin, out_dir = Path(origin), Path(out_dir)
    unknown = sorted(set(sources or {}) - set(INPUTS))
    if unknown:
        raise LegacyInputError(f"not inputs of the snapshot: {', '.join(unknown)}")
    paths = {name: Path((sources or {}).get(name) or origin / relative) for name, relative in INPUTS.items()}
    missing = [str(path) for path in paths.values() if not path.is_file()]
    if missing:
        raise LegacyInputError(f"the snapshot's inputs are missing: {', '.join(missing)}")
    out_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, Any] = {}
    for name, source in paths.items():
        before = sha256_file(source)
        staged = out_dir / f".{name}.partial"
        shutil.copyfile(source, staged)
        # The origin is another session's working directory: a file it rewrote while we copied
        # gives two checksums, and the copy is refused rather than recorded half-written.
        if sha256_file(staged) != before or sha256_file(source) != before:
            staged.unlink()
            raise LegacyInputError(f"{source} changed while it was copied; take the snapshot again")
        staged.replace(out_dir / name)
        _, rows = read_rows(out_dir / name)
        files[name] = {
            "origin": str(source),
            "sha256": before,
            "bytes": (out_dir / name).stat().st_size,
            "rows": len(rows),
            "modified": datetime.fromtimestamp(source.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    for stale in out_dir.glob("*.tsv"):
        if stale.name not in INPUTS:
            stale.unlink()
    record = {
        "taken_on": (today or date.today()).isoformat(),
        "taken_by": "manifest_generation.providers.opengwas.legacy snapshot",
        "origin": str(origin),
        "files": files,
    }
    path = out_dir / SNAPSHOT_RECORD
    path.write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
    return path


@dataclass(frozen=True)
class Snapshot:
    """A checked snapshot: its directory, its record, and each input's rows by name."""

    directory: Path
    record: Mapping[str, Any]
    record_sha256: str
    tables: Mapping[str, list[dict[str, str]]]

    def path(self, name: str) -> Path:
        return self.directory / name

    @property
    def taken_on(self) -> str:
        return str(self.record["taken_on"])


def load_snapshot(directory: Path) -> Snapshot:
    """The snapshot in `directory`, every copy checked against its record first."""
    directory = Path(directory)
    record_path = directory / SNAPSHOT_RECORD
    if not record_path.is_file():
        raise LegacyInputError(f"no snapshot record at {record_path}: run `pixi run opengwas-legacy refresh`")
    record = yaml.safe_load(record_path.read_text(encoding="utf-8")) or {}
    files = record.get("files") or {}
    problems = [f"{name} is not in the record" for name in INPUTS if name not in files]
    tables: dict[str, list[dict[str, str]]] = {}
    for name, facts in files.items():
        path = directory / name
        if not path.is_file():
            problems.append(f"{name} is recorded but missing")
            continue
        if sha256_file(path) != facts.get("sha256"):
            problems.append(f"{name} is not the copy the record names (sha256 differs)")
            continue
        tables[name] = read_rows(path)[1]
    if problems:
        raise LegacyInputError(f"snapshot {directory}: " + "; ".join(problems))
    return Snapshot(directory, record, sha256_file(record_path), tables)


def _sha256sums(folder: Path) -> dict[str, str]:
    """``SHA256SUMS`` in `folder` (``sha256sum`` format), or ``{}`` when it has none."""
    path = folder / "SHA256SUMS"
    if not path.is_file():
        return {}
    listed: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        digest, _, name = line.partition("  ")
        if len(digest) != 64 or not name:
            raise LegacyInputError(f"{path}:{number}: not a sha256sum line: {line!r}")
        listed[name.lstrip("*")] = digest
    return listed


#: A copy of the screen's rows the data session may leave beside its tables. The screen the
#: release reads is the snapshot's; a copy is checked against it and never placed.
SCREEN_COPY = "effect-scale-screen.tsv"
#: Tables the data session keeps beside its reviewed rows that ``place-reviewed`` leaves, by name,
#: and why: no other unknown table is passed over.
NOT_PLACED: Mapping[str, str] = {
    "aliases.tsv": "the data session's map of legacy ids to their successors: not read here",
    "pmids.tsv": "reviewed PubMed IDs: read through the snapshot (legacy_inputs.INPUTS), never placed",
}
#: Where the release config's reviewed tables are named, and the line they follow.
CONFIG_MARKER = "  # has placed them.\n"


def place_reviewed_rows(
    origins: Path | Sequence[Path], generator_dir: Path, splice_ids: Sequence[str], *, today: date | None = None,
    screen: Sequence[Mapping[str, str]] = (), config: Path | None = None, screen_origin: str | None = None,
) -> dict[str, Any]:
    """Check the reviewed tables in each of `origins` and place them in `generator_dir`; return the record.

    Each ``*.tsv`` must be one of :data:`REVIEWED_TABLES`, with exactly its columns, parse with
    the release config's reader, and name only Analyses in `splice_ids`; or be a copy of the
    snapshot's screen (:data:`SCREEN_COPY`) whose every row equals the snapshot's (`screen`), or
    one of :data:`NOT_PLACED`, which is recorded as left, with why. A snapshot whose screen came
    from elsewhere (``refresh --screen``; `screen_origin` is where) does not read the copy, which is
    left and recorded as left, naming that origin.
    When a folder holds a ``SHA256SUMS``, every table in it must be listed with its checksum. A
    table several folders hold is placed as one: their rows in folder order, a later folder's
    row replacing an earlier one for the same Analysis, each replacement recorded. Nothing is
    placed unless every table passes. `config`, when given, gains a ``release_policy`` line for
    each placed table it does not name yet.
    """
    origins = [Path(origins)] if isinstance(origins, (str, Path)) else [Path(o) for o in origins]
    generator_dir = Path(generator_dir)
    wanted = set(splice_ids)
    problems: list[str] = []
    snapshot_screen = {row["analysis_id"]: row for row in screen}
    checked_copies: dict[str, Any] = {}
    found: dict[str, list[tuple[Path, str, tuple[str, ...], list[dict[str, str]]]]] = {}
    for origin in origins:
        if not origin.is_dir():
            raise LegacyInputError(f"no reviewed rows at {origin}")
        sums = _sha256sums(origin)
        tables = sorted(origin.glob("*.tsv"))
        if not tables:
            raise LegacyInputError(f"{origin} holds no reviewed table")
        for path in tables:
            header, rows = read_rows(path)
            if path.name == SCREEN_COPY and screen_origin and Path(screen_origin).resolve() != path.resolve():
                checked_copies[str(path)] = {
                    "sha256": sha256_file(path), "rows": len(rows), "placed": False,
                    "why": f"not read: the snapshot's screen was taken from {screen_origin} (refresh --screen)"}
                continue
            if path.name == SCREEN_COPY:
                differ = [row.get("analysis_id", "?") for row in rows
                          if {k: v for k, v in row.items() if k in header} != {
                              k: v for k, v in snapshot_screen.get(row.get("analysis_id", ""), {}).items() if k in header}]
                if differ:
                    problems.append(f"{path} disagrees with the snapshot's screen for {', '.join(differ[:10])}: "
                                    "refresh the snapshot first")
                else:
                    checked_copies[str(path)] = {"sha256": sha256_file(path), "rows": len(rows), "placed": False,
                                                 "why": "equal to the snapshot's screen, which is read"}
                continue
            if path.name in NOT_PLACED:
                checked_copies[str(path)] = {"sha256": sha256_file(path), "rows": len(rows), "placed": False,
                                             "why": NOT_PLACED[path.name]}
                continue
            if path.name not in REVIEWED_TABLES:
                problems.append(f"{path} is not a reviewed table this collection reads ({', '.join(REVIEWED_TABLES)})")
                continue
            columns, reader = REVIEWED_TABLES[path.name]
            optional = OPTIONAL_COLUMNS.get(path.name, ())
            if header != columns and (not optional or header != (*columns, *optional)):
                problems.append(f"{path} has columns {list(header)}, not {list(columns)}"
                                + (f", optionally followed by {list(optional)}" if optional else ""))
                continue
            digest = sha256_file(path)
            if sums and sums.get(path.name) != digest:
                problems.append(f"{path} is {'not in' if path.name not in sums else 'not the file named by'} SHA256SUMS")
                continue
            try:
                parsed = reader(path)
            except (ReviewedTableError, ValueError) as exc:
                problems.append(f"{path}: {exc}")
                continue
            outside = sorted(set(parsed) - wanted)
            if outside:
                problems.append(f"{path} names Analyses the splice list does not take: {', '.join(outside[:10])}")
                continue
            found.setdefault(path.name, []).append((path, digest, header, rows))
    if problems:
        raise LegacyInputError("reviewed rows refused:\n  - " + "\n  - ".join(problems))
    placed: dict[str, Any] = {}
    for name, sources in found.items():
        merged: dict[str, dict[str, str]] = {}
        replaced: dict[str, str] = {}
        for path, _, _, rows in sources:
            for row in rows:
                if row["analysis_id"] in merged:
                    replaced[row["analysis_id"]] = str(path)
                merged[row["analysis_id"]] = row
        # The widest header any folder gave: a folder without the optional columns gives them blank.
        header = max((h for _, _, h, _ in sources), key=len)
        staged = generator_dir / f".{name}.partial"
        staged.write_text("\t".join(header) + "\n" + "".join(
            "\t".join(row.get(c) or "" for c in header) + "\n" for row in merged.values()), encoding="utf-8")
        REVIEWED_TABLES[name][1](staged)  # the placed table parses as the release reads it
        staged.replace(generator_dir / name)
        placed[name] = {
            "sha256": sha256_file(generator_dir / name), "rows": len(merged),
            "from": [{"origin": str(path), "sha256": digest, "rows": len(rows)} for path, digest, _, rows in sources],
            **({"replaced_by_later_folder": dict(sorted(replaced.items()))} if replaced else {}),
        }
    record = {
        "placed_on": (today or date.today()).isoformat(),
        "placed_by": "manifest_generation.providers.opengwas.legacy place-reviewed",
        "origins": [str(origin) for origin in origins],
        "tables": placed,
        "checked_not_placed": checked_copies,
    }
    if config is not None:
        name_tables(config, generator_dir, placed)
    (generator_dir / REVIEWED_RECORD).write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
    return record


def name_tables(config: Path, generator_dir: Path, placed: Mapping[str, Any]) -> None:
    """Add a ``release_policy`` line to `config` for each placed table it does not name yet."""
    text = config.read_text(encoding="utf-8")
    if CONFIG_MARKER not in text:
        raise LegacyInputError(f"{config}: cannot find where the reviewed tables are named")
    relative = generator_dir.resolve().relative_to(REPO_ROOT) if generator_dir.resolve().is_relative_to(REPO_ROOT) \
        else generator_dir.resolve()
    lines = ""
    for name in placed:
        key = name.removesuffix(".tsv").replace("-", "_")
        if f"\n  {key}:" not in text:
            lines += f"  {key}: {relative / name}\n"
    config.write_text(text.replace(CONFIG_MARKER, CONFIG_MARKER + lines), encoding="utf-8")
