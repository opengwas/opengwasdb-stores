"""The legacy OpenGWAS collection's Acquisition Manifest, with each file's lineage (#647, ADR 0046 §3, §8, §9).

The folders named ``ieu-ab`` are the ieu-a and ieu-b studies'; Biobank Japan's are ``bbj-a``.

Each legacy study on the splice list is read from one GRCh38 GWAS-SSF file, which the data
session made from the legacy GWAS-VCF in up to four recorded steps. Each step wrote a record
beside its output:

| Step | Record | Input -> output |
|---|---|---|
| ``lift`` (``gwas-vcf-to-ssf``, #642) | ``ieu-ab/<id>.conversion.json`` | the legacy VCF -> ``ieu-ab/<id>.h.tsv.gz`` |
| ``merge`` (the X halves, owner 26 Dec 2026) | ``ieu-ab-merged/<id>.merge.json`` | two lifted files -> one |
| ``drop_frequency`` (Chong, owner 27 Dec 2026; ieu-a-1008's placeholder) | none: ``frequency-dropped/README-<id>.txt``, else its ``README.txt`` | a lifted file -> the same with ``effect_allele_frequency`` NA |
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
from manifest_generation import file_lineage
from manifest_generation.connector_tsv import write_connector
from manifest_generation.file_lineage import ChainError, HashCache, check_claims, claims
from manifest_generation.file_lineage import read_record as _record
from manifest_generation.file_lineage import stem as _stem
from manifest_generation.file_lineage import step as _step
from manifest_generation.providers.opengwas.legacy_inputs import Snapshot, repository_path
from ogstores import record_files

#: Where the legacy GWAS-VCFs and their legacy JSON sidecars are.
VCF_ROOT = Path("/data/opengwasdb/raw/gwas-vcf")
#: The legacy site's page for a study.
SOURCE_URL = "https://gwas.mrcieu.ac.uk/datasets/{}/"
LIFT_TOOL = "bcftools +liftover GRCh37 to GRCh38"
COLUMNS: tuple[str, ...] = (
    "source_analysis_id", "status", "location", "bytes", "sha256", "source_url", "sidecar_location",
    "sidecar_bytes", "error", "original_location", "original_sha256", "reformat_tool", "fault", "repair",
    "repair_parameters", "lift",
)
FREQUENCY_COLUMN = "effect_allele_frequency"


def lifted_folder(analysis_id: str) -> str:
    """The folder a legacy study's VCF and lifted file are in: ``bbj-a``, or ``ieu-ab`` for ieu-a and ieu-b."""
    return "bbj-a" if analysis_id.startswith("bbj-a-") else "ieu-ab"


def derivation(path: Path, sha256: str) -> list[dict[str, Any]]:
    """The steps the records say made `path` as `sha256`, first to last; refused if a record is missing.

    The shared steps (``repair``, ``panel_frequency``) are followed by ``file_lineage``, which
    owns that rule for every collection; this collection's own chain starts at a lift, a merge
    or a dropped frequency column (:func:`_legacy_origin`). Records are read only: the checksums
    are claims, which :func:`check_claims` holds to the files' bytes.
    """
    return file_lineage.derivation(path, sha256, earlier=_legacy_origin)


def _legacy_origin(path: Path, sha256: str) -> list[dict[str, Any]]:
    """The steps before a legacy file with no shared record beside it: a merge, a lift or a dropped column."""
    path = Path(path)
    name, folder = _stem(path), path.parent
    where = folder / f"{name}.merge.json"
    if where.is_file():
        record = _record(where)
        file_lineage.require_output(record, where, path, sha256)
        steps: list[dict[str, Any]] = []
        for half in record["merged_from"]:
            steps += derivation(Path(half["file"]), half["sha256"])
        return [*steps, _step("merge", where, [(h["file"], h["sha256"]) for h in record["merged_from"]],
                              (str(path), sha256), alias=record.get("alias"), decided=record.get("decided"))]
    where = folder / f"{name}.conversion.json"
    if where.is_file():
        record = _record(where)
        file_lineage.require_output(record, where, path, sha256)
        return [_step("lift", where, [(record["source_file"], record["source_sha256"])], (str(path), sha256))]
    if folder.name == "frequency-dropped":
        lifted = folder.parent / lifted_folder(name) / path.name
        lifted_record = lifted.with_name(f"{name}.conversion.json")
        if not lifted_record.is_file():
            raise ChainError("error", f"{path}: the lifted file it was made from has no record ({lifted_record})")
        lifted_sha = _record(lifted_record).get("output_sha256", "")
        # A study's own note, where it has one; the folder's README.txt covers the rest.
        note = next((n for n in (folder / f"README-{name}.txt", folder / "README.txt") if n.is_file()), None)
        return [*derivation(lifted, lifted_sha),
                _step("drop_frequency", note,
                      [(str(lifted), lifted_sha)], (str(path), sha256))]
    raise ChainError("error", f"{path}: no record beside it says how it was made")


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
        sidecar = VCF_ROOT / lifted_folder(analysis_id) / analysis_id / f"{analysis_id}.json"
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
    if steps[-1]["step"] == "repair":
        return file_lineage.changed_file_cells(steps) or {}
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
        record_files.stored(out).unlink()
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


default_workers = file_lineage.default_workers
