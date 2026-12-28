"""Follow a file acquisition changed back to the file a provider published, record by record (#647).

A file acquisition changed has a record beside it, written by the step that made it, naming the
step's input and output by path and sha256. Two steps are shared by every Source Collection:

| Step | Record beside the output | Input -> output |
|---|---|---|
| ``panel_frequency`` (#640, #649) | ``<id>.frequency.json`` | a file -> the same with the LD panel's frequencies |
| ``repair`` (``source_repair``, ADR 0046 §9) | ``<id>.repair.json`` | a file -> the repaired copy |

:func:`derivation` walks those records from the file a study is read from back towards its
origin. Where neither record is beside a file, the walk asks the collection (``earlier``): the
GWAS Catalog's origin is the download its Acquisition Manifest keeps, the legacy OpenGWAS
collection's a lift, a merge or a dropped frequency column, each with its own record. So each
collection's writer states only how its own chain starts, and the rule for the shared steps has
one owner. The walk reads records only: the checksums are claims, which :func:`check_claims`
holds to the bytes, hashed once each through :class:`HashCache`.
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ogstores.bundle import REPAIR_PARAMETERS, repair_parameters_text

from manifest_generation.source_inventory import sha256_file

#: The recorded steps every collection shares, in the order a file's records are looked for.
SHARED_STEPS: tuple[tuple[str, str], ...] = (("repair", "repair.json"), ("panel_frequency", "frequency.json"))
#: The tool a panel-filled file's lineage names, with the record's ``filler_version``.
PANEL_FREQUENCY_TOOL = "manifest_generation.panel_frequency"

#: ``earlier(path, sha256)``: the steps before a file that has no shared record beside it, or a
#: :class:`ChainError`; ``[]`` when the file is the collection's origin.
Earlier = Callable[[Path, str], list[dict[str, Any]]]


class ChainError(ValueError):
    """A file cannot be followed back to its origin, checksum by checksum.

    ``status`` is the readiness status a writer that keeps the study as a non-ready row gives it.
    """

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def stem(path: Path) -> str:
    """The study's name in a file name: what its records are named by."""
    return Path(path).name.removesuffix(".gz").removesuffix(".tsv").removesuffix(".h")


def read_record(path: Path) -> dict[str, Any]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ChainError("error", f"{path}: not a readable record: {exc}") from exc


def step(kind: str, record: Path | None, inputs: Sequence[tuple[str, str]], output: tuple[str, str],
         **extra: Any) -> dict[str, Any]:
    """One step of a derivation: its record and the record's sha256, its inputs and its output."""
    entry: dict[str, Any] = {"step": kind}
    if record is not None:
        entry["record"] = str(record)
        entry["record_sha256"] = sha256_file(Path(record))
    entry["inputs"] = [{"location": location, "sha256": sha} for location, sha in inputs]
    entry["output"] = {"location": output[0], "sha256": output[1]}
    entry.update(extra)
    return entry


def require_output(record: Mapping[str, Any], where: Path, path: Path, sha256: str) -> None:
    """Refuse a record that does not name `path`, as `sha256`, as its output."""
    # A relative and an absolute spelling of one file are the same file.
    if Path(str(record.get("output_file", ""))).resolve() != Path(path).resolve():
        raise ChainError("error", f"{where} records the output {record.get('output_file')!r}, not {path}")
    if record.get("output_sha256") != sha256:
        raise ChainError(
            "checksum_mismatch",
            f"{where} records the output sha256 {record.get('output_sha256')!r}; the chain needs {sha256} for {path}",
        )


def derivation(path: Path, sha256: str, *, earlier: Earlier) -> list[dict[str, Any]]:
    """The steps the records say made `path` as `sha256`, first to last.

    A ``repair`` or ``panel_frequency`` record beside `path` must name it, and `sha256`, as its
    output; the walk then continues from the record's input. A file with neither is handed to
    `earlier`, which returns the steps before it, ``[]`` for the collection's origin, or refuses.
    """
    path = Path(path)
    name, folder = stem(path), path.parent
    for kind, suffix in SHARED_STEPS:
        where = folder / f"{name}.{suffix}"
        if where.is_file():
            record = read_record(where)
            require_output(record, where, path, sha256)
            source, source_sha = Path(str(record["source_file"])), str(record["source_sha256"])
            extra = {key: record[key] for key in ("repair", "fault", "repair_tool_version") if key in record}
            if kind == "panel_frequency":
                # A record written before --fill-gaps (#649) has no fill_gaps: it filled every row.
                extra = {key: record.get(key) for key in ("panel_id", "panel_sha256", "filler_version")}
                extra["fill_gaps"] = bool(record.get("fill_gaps", False))
            return [*derivation(source, source_sha, earlier=earlier),
                    step(kind, where, [(str(source), source_sha)], (str(path), sha256), **extra)]
    return earlier(path, sha256)


def claims(steps: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Every file a derivation names, with the sha256 its records claim for it."""
    claimed: dict[str, str] = {}
    for entry in steps:
        for named in [*entry["inputs"], entry["output"]]:
            location, sha = str(named["location"]), str(named["sha256"])
            if claimed.setdefault(location, sha) != sha:
                raise ChainError("checksum_mismatch",
                                 f"two records claim {location} is {claimed[location]} and {sha}")
    return claimed


def check_claims(claimed: Mapping[str, str], hashes: Mapping[str, str | None]) -> None:
    """Refuse the first file that is gone or is not the bytes its records claim."""
    for location, sha in claimed.items():
        actual = hashes.get(location)
        if actual is None:
            raise ChainError("missing_file", f"{location}, which its records name as {sha}, is not a file")
        if actual != sha:
            raise ChainError("checksum_mismatch", f"{location} is sha256 {actual}, not the {sha} its records claim")


def changed_file_cells(steps: Sequence[Mapping[str, Any]]) -> dict[str, str] | None:
    """The lineage cells of a file whose last step is shared, or ``None`` for any other last step.

    A repaired copy's original is the repair's input, with its ``fault``, ``repair`` and
    ``repair_parameters``, because the panel marker and the decided repair are followed from it.
    A panel-filled file's original is the file it was filled from.
    """
    if not steps:
        return None
    last = steps[-1]
    if last["step"] == "repair":
        record = read_record(Path(last["record"]))
        parameters = {k: record[k] for k in REPAIR_PARAMETERS if record.get(k) not in (None, "")}
        return {
            "original_location": record["source_file"], "original_sha256": record["source_sha256"],
            "reformat_tool": f"{record['repair_tool']} {record['repair_tool_version']}",
            "fault": record["fault"], "repair": record["repair"],
            "repair_parameters": repair_parameters_text(parameters) if parameters else "",
        }
    if last["step"] == "panel_frequency":
        source = last["inputs"][0]
        return {
            "original_location": source["location"], "original_sha256": source["sha256"],
            "reformat_tool": f"{PANEL_FREQUENCY_TOOL} {last['filler_version']}",
        }
    return None


class HashCache:
    """sha256 by ``(path, size, mtime_ns, device, inode, ctime_ns)``, kept in a TSV between runs.

    A file changed in any of those is hashed again: a different file restored at the same path
    with its size and mtime kept has another inode or ctime (#647 review 2). An entry an older
    cache wrote, keyed by path, size and mtime alone, is not trusted and the file is read again.
    Each file is stat'ed again after it is hashed, and one that changed meanwhile is never cached.

    ``verified`` holds pairs of checksums a collection compared by reading both files (the legacy
    collection's dropped frequency column), kept in the same file.
    """

    COLUMNS = ("path", "size", "mtime_ns", "device", "inode", "ctime_ns", "sha256")
    Key = tuple[str, int, int, int, int, int]

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path is not None else None
        self.entries: dict[HashCache.Key, str] = {}
        self.verified: set[tuple[str, str]] = set()
        if self.path is not None and self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines()[1:]:
                cells = line.split("\t")
                if len(cells) == 4 and cells[0] == "drop_frequency_verified":
                    self.verified.add((cells[1], cells[2]))
                elif len(cells) == len(self.COLUMNS):
                    self.entries[(cells[0], *map(int, cells[1:6]))] = cells[6]  # type: ignore[index]

    @staticmethod
    def key(path: str) -> "HashCache.Key | None":
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            return None
        return (path, stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino, stat.st_ctime_ns)

    def _hash_stable(self, path: str, key: "HashCache.Key") -> tuple[str, bool]:
        """The file's sha256, and whether it held still while it was read (and may be cached)."""
        digest = sha256_file(Path(path))
        if self.key(path) == key:
            return digest, True
        again = self.key(path)
        digest = sha256_file(Path(path))
        if again is not None and self.key(path) == again:
            return digest, False
        raise OSError(f"{path} changed while it was hashed, twice; nothing is recorded for it")

    def hash_all(self, paths: Sequence[str], workers: int) -> dict[str, str | None]:
        """Each path's sha256 (``None`` when it is not a file), hashing only what the cache lacks."""
        found: dict[str, str | None] = {}
        todo: list[tuple[str, HashCache.Key]] = []
        for path in dict.fromkeys(paths):
            key = self.key(path)
            if key is None or not Path(path).is_file():
                found[path] = None
            elif key in self.entries:
                found[path] = self.entries[key]
            else:
                todo.append((path, key))
        todo.sort(key=lambda item: -item[1][1])  # largest first, so the pool ends together
        if todo:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                for (path, key), (digest, held) in zip(todo, pool.map(lambda item: self._hash_stable(*item), todo)):
                    found[path] = digest
                    if held:
                        self.entries[key] = digest
        return found

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rows = ["\t".join(self.COLUMNS)]
        rows += ["\t".join(map(str, (*key, d))) for key, d in sorted(self.entries.items())]
        rows += [f"drop_frequency_verified\t{a}\t{b}\t-" for a, b in sorted(self.verified)]
        staged = self.path.with_name(f".{self.path.name}.{os.getpid()}")
        staged.write_text("\n".join(rows) + "\n", encoding="utf-8")
        os.replace(staged, self.path)


def default_workers() -> int:
    return max(1, min(32, len(os.sched_getaffinity(0))))
