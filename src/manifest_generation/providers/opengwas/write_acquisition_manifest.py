"""The legacy OpenGWAS collection's Acquisition Manifest, with each file's lineage (#647, ADR 0046 §3, §8, §9).

Each legacy study on the splice list is read from one GRCh38 GWAS-SSF file, which the data
session made from the legacy GWAS-VCF in up to four recorded steps. Each step wrote a record
beside its output:

| Step | Record | Input -> output |
|---|---|---|
| ``lift`` (``gwas-vcf-to-ssf``, #642) | ``ieu-ab/<id>.conversion.json`` | the legacy VCF -> ``ieu-ab/<id>.h.tsv.gz`` |
| ``merge`` (the X halves, owner 26 Dec 2026) | ``ieu-ab-merged/<id>.merge.json`` | two lifted files -> one |
| ``drop_frequency`` (Chong, owner 27 Dec 2026) | none: ``frequency-dropped/README.txt`` | a lifted file -> the same with ``effect_allele_frequency`` NA |
| ``panel_frequency`` (#644, #649) | ``panel-frequency/ieu-ab/<id>.frequency.json`` | -> the file with the panel's frequencies |
| ``repair`` (``repair-source``, ADR 0046 §9) | ``repaired/<id>.repair.json`` | -> the repaired copy |

The writer walks each study's file back to its VCF, record by record, collecting every checksum a
record claims for a file: each step's input and output, the legacy VCF and the file the study is
read from. Then every distinct file is hashed once, in parallel, and each claim is checked against
the bytes: a file that is not what its record says is a ``checksum_mismatch`` row, a file that is
gone a ``missing_file`` row, so a broken link makes the study not ready. Hashes are kept in a cache
keyed by path, size and modification time (``HashCache``), so a refresh reads only what changed.
The one step with no record, ``drop_frequency``, is checked by comparing both files with every
column but ``effect_allele_frequency`` projected away, in native streaming batches (``pigz``,
``cut``), and that column of the dropped file must be ``NA`` throughout; a verified pair is cached
by both checksums.

Each row records what Manifest Generation reads (``acquisition_manifest``): a repaired copy's
lineage is the repair's (its input, ``fault``, ``repair``, ``repair_parameters``), because the
panel marker and the decided repair are followed from it; any other file's original is the legacy
VCF, and a file with one lift carries its ``lift`` cell, so ``source_lifts.tsv`` names it. The
whole derivation of every study -- each step's record and its sha256, inputs and output -- is in
the pass lineage beside the manifest (``<stem>.meta.yaml``), which freeze checksums into the
inventory's provenance. A study whose chain cannot be followed gets a non-ready row
(``missing_file``, ``checksum_mismatch`` or ``error``) naming why, so freeze keeps it as an
explained absence and the readiness report lists it.
"""

from __future__ import annotations

import gzip
import json
import os
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from manifest_generation.acquisition_manifest import (
    ACQUISITION_MANIFEST,
    AcquisitionManifestError,
    lifted_lineage,
    load_acquisition_manifest,
    pass_lineage_path,
)
from manifest_generation.connector_tsv import write_connector
from manifest_generation.providers.opengwas.legacy_inputs import Snapshot, repository_path, sha256_file
from ogstores.bundle import REPAIR_PARAMETERS, repair_parameters_text

#: Where the legacy GWAS-VCFs and their legacy JSON sidecars are.
VCF_ROOT = Path("/data/opengwasdb/raw/gwas-vcf/ieu-ab")
#: The legacy site's page for a study.
SOURCE_URL = "https://gwas.mrcieu.ac.uk/datasets/{}/"
LIFT_TOOL = "bcftools +liftover GRCh37 to GRCh38"
COLUMNS: tuple[str, ...] = (
    "source_analysis_id", "status", "location", "bytes", "sha256", "source_url", "sidecar_location",
    "sidecar_bytes", "error", "original_location", "original_sha256", "reformat_tool", "fault", "repair",
    "repair_parameters", "lift",
)
FREQUENCY_COLUMN = "effect_allele_frequency"


class ChainError(ValueError):
    """A study's file cannot be followed back to its legacy VCF, checksum by checksum."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def _stem(path: Path) -> str:
    return path.name.removesuffix(".gz").removesuffix(".tsv").removesuffix(".h")


def _record(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ChainError("error", f"{path}: not a readable record: {exc}") from exc


def _step(kind: str, record: Path | None, inputs: Sequence[tuple[str, str]], output: tuple[str, str], **extra: Any) -> dict:
    step: dict[str, Any] = {"step": kind}
    if record is not None:
        step["record"] = str(record)
        step["record_sha256"] = sha256_file(record)
    step["inputs"] = [{"location": location, "sha256": sha} for location, sha in inputs]
    step["output"] = {"location": output[0], "sha256": output[1]}
    step.update(extra)
    return step


def derivation(path: Path, sha256: str) -> list[dict[str, Any]]:
    """The steps the records say made `path` as `sha256`, first to last; refused if a record is missing.

    Records are found beside the file each step wrote, by the study's name. A record must name
    `path` as its output and `sha256` as the output's checksum. This reads records only: the
    checksums are claims, which :func:`check_claims` holds to the files' bytes.
    """
    path = Path(path)
    name, folder = _stem(path), path.parent

    def output_of(record: Mapping[str, Any], where: Path) -> None:
        if Path(record.get("output_file", "")).resolve() != path.resolve():
            raise ChainError("error", f"{where} records the output {record.get('output_file')!r}, not {path}")
        if record.get("output_sha256") != sha256:
            raise ChainError(
                "checksum_mismatch",
                f"{where} records the output sha256 {record.get('output_sha256')!r}; the chain needs {sha256}",
            )

    for kind, suffix in (("repair", "repair.json"), ("panel_frequency", "frequency.json")):
        where = folder / f"{name}.{suffix}"
        if where.is_file():
            record = _record(where)
            output_of(record, where)
            source, source_sha = Path(record["source_file"]), record["source_sha256"]
            extra = {key: record[key] for key in ("repair", "fault", "repair_tool_version") if key in record}
            if kind == "panel_frequency":
                # A record written before --fill-gaps (#649) has no fill_gaps: it filled every row.
                extra = {key: record.get(key) for key in ("panel_id", "panel_sha256", "filler_version")}
                extra["fill_gaps"] = bool(record.get("fill_gaps", False))
            return [*derivation(source, source_sha),
                    _step(kind, where, [(str(source), source_sha)], (str(path), sha256), **extra)]
    where = folder / f"{name}.merge.json"
    if where.is_file():
        record = _record(where)
        output_of(record, where)
        steps: list[dict[str, Any]] = []
        for half in record["merged_from"]:
            steps += derivation(Path(half["file"]), half["sha256"])
        return [*steps, _step("merge", where, [(h["file"], h["sha256"]) for h in record["merged_from"]],
                              (str(path), sha256), alias=record.get("alias"), decided=record.get("decided"))]
    where = folder / f"{name}.conversion.json"
    if where.is_file():
        record = _record(where)
        output_of(record, where)
        return [_step("lift", where, [(record["source_file"], record["source_sha256"])], (str(path), sha256))]
    if folder.name == "frequency-dropped":
        lifted = folder.parent / "ieu-ab" / path.name
        lifted_record = folder.parent / "ieu-ab" / f"{name}.conversion.json"
        if not lifted_record.is_file():
            raise ChainError("error", f"{path}: the lifted file it was made from has no record ({lifted_record})")
        lifted_sha = _record(lifted_record).get("output_sha256", "")
        return [*derivation(lifted, lifted_sha),
                _step("drop_frequency", folder / "README.txt" if (folder / "README.txt").is_file() else None,
                      [(str(lifted), lifted_sha)], (str(path), sha256))]
    raise ChainError("error", f"{path}: no record beside it says how it was made")


def claims(steps: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Every file a derivation names, with the sha256 its records claim for it."""
    claimed: dict[str, str] = {}
    for step in steps:
        for entry in [*step["inputs"], step["output"]]:
            location, sha = str(entry["location"]), str(entry["sha256"])
            if claimed.setdefault(location, sha) != sha:
                raise ChainError("checksum_mismatch",
                                 f"two records claim {location} is {claimed[location]} and {sha}")
    return claimed


class HashCache:
    """sha256 by ``(path, size, mtime_ns)``, kept in a TSV between runs; a changed file is hashed again."""

    COLUMNS = ("path", "size", "mtime_ns", "sha256")

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path is not None else None
        self.entries: dict[tuple[str, int, int], str] = {}
        self.verified: set[tuple[str, str]] = set()
        if self.path is not None and self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines()[1:]:
                cells = line.split("\t")
                if len(cells) == 4 and cells[0] == "drop_frequency_verified":
                    self.verified.add((cells[1], cells[2]))
                elif len(cells) == 4:
                    self.entries[(cells[0], int(cells[1]), int(cells[2]))] = cells[3]

    @staticmethod
    def key(path: str) -> tuple[str, int, int] | None:
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            return None
        return (path, stat.st_size, stat.st_mtime_ns)

    def hash_all(self, paths: Sequence[str], workers: int) -> dict[str, str | None]:
        """Each path's sha256 (``None`` when it is not a file), hashing only what the cache lacks."""
        found: dict[str, str | None] = {}
        todo: list[tuple[str, tuple[str, int, int]]] = []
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
                for (path, key), digest in zip(todo, pool.map(lambda item: sha256_file(Path(item[0])), todo)):
                    found[path] = self.entries[key] = digest
        return found

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rows = ["\t".join(self.COLUMNS)]
        rows += [f"{p}\t{s}\t{m}\t{d}" for (p, s, m), d in sorted(self.entries.items())]
        rows += [f"drop_frequency_verified\t{a}\t{b}\t-" for a, b in sorted(self.verified)]
        staged = self.path.with_name(f".{self.path.name}.{os.getpid()}")
        staged.write_text("\n".join(rows) + "\n", encoding="utf-8")
        os.replace(staged, self.path)


def check_claims(claimed: Mapping[str, str], hashes: Mapping[str, str | None]) -> None:
    """Refuse the first file that is gone or is not the bytes its records claim."""
    for location, sha in claimed.items():
        actual = hashes.get(location)
        if actual is None:
            raise ChainError("missing_file", f"{location}, which its records name as {sha}, is not a file")
        if actual != sha:
            raise ChainError("checksum_mismatch", f"{location} is sha256 {actual}, not the {sha} its records claim")


def verify_frequency_dropped(lifted: Path, dropped: Path) -> int:
    """Rows compared: `dropped` must be `lifted` with every ``effect_allele_frequency`` ``NA``.

    Both files are streamed through ``pigz -dc | cut --complement`` with the frequency column
    projected away and compared in 16 MiB batches; a second pass of `dropped` through ``cut`` and
    ``grep`` counts frequency cells that are not ``NA``. Native code reads every byte; Python only
    compares buffers. Checksums are the caller's (:class:`HashCache`).
    """
    with gzip.open(lifted, "rt", encoding="utf-8") as a, gzip.open(dropped, "rt", encoding="utf-8") as b:
        header_a, header_b = a.readline().rstrip("\n").split("\t"), b.readline().rstrip("\n").split("\t")
    if header_a != header_b or FREQUENCY_COLUMN not in header_a:
        raise ChainError("error", f"{dropped}: its header is not {lifted}'s, with {FREQUENCY_COLUMN}")
    field = str(header_a.index(FREQUENCY_COLUMN) + 1)

    def projected(path: Path) -> tuple[subprocess.Popen, subprocess.Popen]:
        unzip = subprocess.Popen(["pigz", "-dc", str(path)], stdout=subprocess.PIPE)
        cut = subprocess.Popen(["cut", "--complement", "-f", field], stdin=unzip.stdout, stdout=subprocess.PIPE)
        unzip.stdout.close()
        return unzip, cut

    left, right = projected(lifted), projected(dropped)
    frequencies = subprocess.Popen(
        f"pigz -dc {shlex.quote(str(dropped))} | tail -n +2 | cut -f {field} | LC_ALL=C grep -cvx NA",
        shell=True, stdout=subprocess.PIPE)
    lines, problem = 0, ""
    try:
        while True:
            chunk_a, chunk_b = left[1].stdout.read(1 << 24), right[1].stdout.read(1 << 24)
            if chunk_a != chunk_b:
                size = min(len(chunk_a), len(chunk_b))
                at = next((i for i in range(0, size, 4096) if chunk_a[i:i + 4096] != chunk_b[i:i + 4096]), size)
                at = next((i for i in range(at, min(at + 4096, size)) if chunk_a[i] != chunk_b[i]), at)
                problem = (f"{dropped}: line {lines + chunk_a.count(b'\n', 0, at) + 1} is not {lifted}'s "
                           f"with {FREQUENCY_COLUMN} NA")
                break
            if not chunk_a:
                break
            lines += chunk_a.count(b"\n")
    finally:
        for unzip, cut in (left, right):
            cut.stdout.close()
            cut.wait()
            unzip.wait()
    not_na = int((frequencies.communicate()[0] or b"0").strip() or 0)
    if problem:
        raise ChainError("error", problem)
    if not_na:
        raise ChainError("error", f"{dropped}: {not_na} {FREQUENCY_COLUMN} cell(s) are not NA")
    failed = [p.args for p in (*left, *right) if p.returncode not in (0, -13)]
    if failed:
        raise ChainError("error", f"reading {lifted} and {dropped} failed: {failed}")
    return lines - 1


@dataclass
class Acquired:
    """One study's row and derivation, or why it has no usable file."""

    analysis_id: str
    row: dict[str, str]
    derivation: list[dict[str, Any]] = field(default_factory=list)


def acquire_all(jobs: Sequence[tuple[str, str]], cache: HashCache, *, workers: int) -> list[Acquired]:
    """Every study's row: records walked, every distinct file hashed once, every claim checked."""
    files = [path for _, path in jobs]
    hashes = cache.hash_all(files, workers)
    walked: dict[str, tuple[list[dict[str, Any]], dict[str, str]] | ChainError] = {}
    for analysis_id, source_file in jobs:
        sha = hashes.get(source_file)
        if sha is None:
            continue
        try:
            steps = derivation(Path(source_file), sha)
            walked[analysis_id] = (steps, claims(steps))
        except ChainError as exc:
            walked[analysis_id] = exc
    named = [loc for item in walked.values() if not isinstance(item, ChainError) for loc in item[1]]
    hashes.update(cache.hash_all(named, workers))
    pairs = {}
    for analysis_id, item in walked.items():
        if isinstance(item, ChainError):
            continue
        for step in item[0]:
            if step["step"] == "drop_frequency":
                pair = (step["inputs"][0]["sha256"], step["output"]["sha256"])
                if pair not in cache.verified:
                    pairs[pair] = (Path(step["inputs"][0]["location"]), Path(step["output"]["location"]))
    verified: dict[tuple[str, str], int | ChainError] = {}
    if pairs:
        def check(pair):
            # Only a pair whose files are the claimed bytes is worth reading.
            lifted, dropped = pairs[pair]
            if hashes.get(str(lifted)) != pair[0] or hashes.get(str(dropped)) != pair[1]:
                return pair, None
            try:
                return pair, verify_frequency_dropped(lifted, dropped)
            except ChainError as exc:
                return pair, exc
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(pairs)))) as pool:
            for pair, outcome in pool.map(check, pairs):
                if outcome is not None:
                    verified[pair] = outcome
                    if not isinstance(outcome, ChainError):
                        cache.verified.add(pair)
    acquired: list[Acquired] = []
    for analysis_id, source_file in jobs:
        path = Path(source_file)
        row: dict[str, str] = {"source_analysis_id": analysis_id, "source_url": SOURCE_URL.format(analysis_id)}
        sidecar = VCF_ROOT / analysis_id / f"{analysis_id}.json"
        if sidecar.is_file():
            row.update(sidecar_location=str(sidecar), sidecar_bytes=str(sidecar.stat().st_size))
        sha = hashes.get(source_file)
        if sha is None:
            acquired.append(Acquired(analysis_id, {**row, "status": "missing_file", "location": str(path),
                                                   "error": f"the splice list's source_file {path} does not exist"}))
            continue
        facts = {"location": str(path), "bytes": str(path.stat().st_size), "sha256": sha}
        item = walked[analysis_id]
        try:
            if isinstance(item, ChainError):
                raise item
            steps, claimed = item
            check_claims(claimed, hashes)
            for step in steps:
                if step["step"] == "drop_frequency":
                    pair = (step["inputs"][0]["sha256"], step["output"]["sha256"])
                    outcome = verified.get(pair)
                    if isinstance(outcome, ChainError):
                        raise outcome
                    step["verified"] = "every row compared, frequencies NA"
                    if isinstance(outcome, int):
                        step["verified_rows"] = outcome
            row.update(facts, status="ok", **lineage_cells(steps, sha))
        except (ChainError, AcquisitionManifestError) as exc:
            status = exc.status if isinstance(exc, ChainError) else "error"
            acquired.append(Acquired(analysis_id, {**row, **facts, "status": status, "error": str(exc)}))
            continue
        acquired.append(Acquired(analysis_id, row, steps))
    return acquired


def acquire_one(analysis_id: str, source_file: str, cache: HashCache | None = None) -> Acquired:
    """One study's row (see :func:`acquire_all`)."""
    return acquire_all([(analysis_id, source_file)], cache or HashCache(None), workers=4)[0]


def lineage_cells(steps: Sequence[Mapping[str, Any]], sha256: str) -> dict[str, str]:
    """The one level of lineage Manifest Generation reads, from a derivation (see the module docstring)."""
    last = steps[-1]
    if last["step"] == "repair":
        record = _record(Path(last["record"]))
        parameters = {k: record[k] for k in REPAIR_PARAMETERS if record.get(k) not in (None, "")}
        return {
            "original_location": record["source_file"], "original_sha256": record["source_sha256"],
            "reformat_tool": f"{record['repair_tool']} {record['repair_tool_version']}",
            "fault": record["fault"], "repair": record["repair"],
            "repair_parameters": repair_parameters_text(parameters) if parameters else "",
        }
    lifts = [step for step in steps if step["step"] == "lift"]
    later = [step["step"] for step in steps if step["step"] != "lift"]
    if len(lifts) == 1:
        lifted = lifts[0]
        cells = lifted_lineage(Path(lifted["record"]), acquired_sha256=lifted["output"]["sha256"])
        if later:
            cells["reformat_tool"] = f"{LIFT_TOOL}, then {', '.join(later)} (pass lineage)"
        return cells
    first = lifts[0]["inputs"][0]
    return {
        "original_location": first["location"], "original_sha256": first["sha256"],
        "reformat_tool": f"{LIFT_TOOL} of {len(lifts)} VCFs, then {', '.join(later)} (pass lineage)",
    }


def write_acquisition_manifest(
    snapshot: Snapshot, analysis_ids: Sequence[str], out: Path, *, workers: int = 32,
    hash_cache: Path | None = None,
) -> tuple[list[Acquired], Path]:
    """Write the manifest for `analysis_ids` (their splice-list files) and its pass lineage."""
    out = Path(out)
    files = {row["analysis_id"]: row["source_file"] for row in snapshot.tables["splice-list.tsv"]}
    unknown = [a for a in analysis_ids if not files.get(a)]
    if unknown:
        raise AcquisitionManifestError(f"the splice list gives no source_file for {', '.join(unknown[:10])}")
    cache = HashCache(hash_cache)
    acquired = acquire_all([(a, files[a]) for a in analysis_ids], cache, workers=workers)
    cache.save()
    write_connector(out, ACQUISITION_MANIFEST, COLUMNS, [a.row for a in acquired])
    try:
        manifest = load_acquisition_manifest(out)
    except AcquisitionManifestError:
        out.unlink()
        raise
    sidecar = pass_lineage_path(out)
    document = {
        "acquisition_manifest": out.name,
        "sha256": manifest.sha256,
        "rows": len(manifest.entries),
        "readiness_counts": manifest.readiness_counts,
        "written_by": "manifest_generation.providers.opengwas.write_acquisition_manifest",
        "snapshot": {"directory": repository_path(snapshot.directory), "taken_on": snapshot.taken_on,
                     "record_sha256": snapshot.record_sha256},
        "rule": "every file a record names, the legacy VCF and the file read included, is hashed and must be the "
                "bytes its records claim; drop_frequency, which has no record, is read and compared",
        "derivations": {a.analysis_id: a.derivation for a in acquired if a.derivation},
        "refused": {a.analysis_id: {"status": a.row["status"], "error": a.row.get("error", "")}
                    for a in acquired if not a.derivation},
    }
    sidecar.write_text(yaml.safe_dump(document, sort_keys=False, width=120), encoding="utf-8")
    return acquired, sidecar


def default_workers() -> int:
    return max(1, min(32, len(os.sched_getaffinity(0))))
