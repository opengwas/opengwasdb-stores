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

The writer walks each study's file back to its VCF, record by record, and refuses a link whose
checksums do not meet: every step's recorded input must be the output its producer records. The
one step with no record, ``drop_frequency``, is checked by reading both files: every line must be
the lifted file's, with ``effect_allele_frequency`` ``NA``, and the dropped file must have the
checksum the frequency record names. The file the study is read from is hashed once, here, and
must be the last record's output. Workers each take whole studies, so every file is read once.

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
import hashlib
import json
import os
from concurrent.futures import ProcessPoolExecutor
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
    """The steps that made `path` (whose checksum is `sha256`), first to last; refused if a link fails.

    Records are found beside the file each step wrote, by the study's name. A record must name
    `path` as its output and `sha256` as the output's checksum.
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
        rows = verify_frequency_dropped(lifted, lifted_sha, path, sha256)
        return [*derivation(lifted, lifted_sha),
                _step("drop_frequency", folder / "README.txt" if (folder / "README.txt").is_file() else None,
                      [(str(lifted), lifted_sha)], (str(path), sha256), verified_rows=rows)]
    raise ChainError("error", f"{path}: no record beside it says how it was made")


def verify_frequency_dropped(lifted: Path, lifted_sha: str, dropped: Path, dropped_sha: str) -> int:
    """Rows compared: `dropped` must be `lifted` with every effect_allele_frequency ``NA``.

    Both files are read once, line by line, and both checksums are taken from the bytes read.
    """
    digests = {"lifted": hashlib.sha256(), "dropped": hashlib.sha256()}

    def lines(path: Path, which: str):
        with path.open("rb") as raw:
            class Tee:
                def read(self, size: int = -1) -> bytes:
                    chunk = raw.read(size)
                    digests[which].update(chunk)
                    return chunk
            with gzip.open(Tee(), "rt", encoding="utf-8") as text:  # type: ignore[arg-type]
                yield from text
            while chunk := raw.read(1 << 20):  # anything after the gzip stream
                digests[which].update(chunk)

    rows = 0
    column = -1
    left, right = lines(lifted, "lifted"), lines(dropped, "dropped")
    for number, (a, b) in enumerate(zip(left, right, strict=True), 1):
        cells_a, cells_b = a.rstrip("\n").split("\t"), b.rstrip("\n").split("\t")
        if number == 1:
            if cells_a != cells_b or FREQUENCY_COLUMN not in cells_a:
                raise ChainError("error", f"{dropped}: its header is not {lifted}'s, with {FREQUENCY_COLUMN}")
            column = cells_a.index(FREQUENCY_COLUMN)
            continue
        if cells_b[column] != "NA" or cells_a[:column] + cells_a[column + 1:] != cells_b[:column] + cells_b[column + 1:]:
            raise ChainError("error", f"{dropped}: line {number} is not {lifted}'s with {FREQUENCY_COLUMN} NA")
        rows += 1
    for which, path, expected in (("lifted", lifted, lifted_sha), ("dropped", dropped, dropped_sha)):
        if digests[which].hexdigest() != expected:
            raise ChainError("checksum_mismatch", f"{path} is sha256 {digests[which].hexdigest()}, not {expected}")
    return rows


@dataclass
class Acquired:
    """One study's row and derivation, or why it has no usable file."""

    analysis_id: str
    row: dict[str, str]
    derivation: list[dict[str, Any]] = field(default_factory=list)


def acquire_one(analysis_id: str, source_file: str) -> Acquired:
    """The study's Acquisition Manifest row: its file hashed once, then its chain followed back."""
    path = Path(source_file)
    row: dict[str, str] = {"source_analysis_id": analysis_id, "source_url": SOURCE_URL.format(analysis_id)}
    sidecar = VCF_ROOT / analysis_id / f"{analysis_id}.json"
    if sidecar.is_file():
        row.update(sidecar_location=str(sidecar), sidecar_bytes=str(sidecar.stat().st_size))
    if not path.is_file():
        return Acquired(analysis_id, {**row, "status": "missing_file", "location": str(path),
                                      "error": f"the splice list's source_file {path} does not exist"})
    sha256 = sha256_file(path)
    facts = {"location": str(path), "bytes": str(path.stat().st_size), "sha256": sha256}
    try:
        steps = derivation(path, sha256)
        row.update(facts, status="ok", **lineage_cells(steps, sha256))
    except (ChainError, AcquisitionManifestError) as exc:
        status = exc.status if isinstance(exc, ChainError) else "error"
        return Acquired(analysis_id, {**row, **facts, "status": status, "error": str(exc)})
    return Acquired(analysis_id, row, steps)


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


def _acquire(args: tuple[str, str]) -> Acquired:
    return acquire_one(*args)


def write_acquisition_manifest(
    snapshot: Snapshot, analysis_ids: Sequence[str], out: Path, *, workers: int = 32,
) -> tuple[list[Acquired], Path]:
    """Write the manifest for `analysis_ids` (their splice-list files) and its pass lineage."""
    out = Path(out)
    files = {row["analysis_id"]: row["source_file"] for row in snapshot.tables["splice-list.tsv"]}
    unknown = [a for a in analysis_ids if not files.get(a)]
    if unknown:
        raise AcquisitionManifestError(f"the splice list gives no source_file for {', '.join(unknown[:10])}")
    jobs = [(a, files[a]) for a in analysis_ids]
    if workers > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs) or 1)) as pool:
            acquired = list(pool.map(_acquire, jobs, chunksize=1))
    else:
        acquired = [_acquire(job) for job in jobs]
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
        "rule": "each step's recorded input is the output its producer records; the file read is hashed here "
                "and is the last record's output; drop_frequency, which has no record, is read and compared",
        "derivations": {a.analysis_id: a.derivation for a in acquired if a.derivation},
        "refused": {a.analysis_id: {"status": a.row["status"], "error": a.row.get("error", "")}
                    for a in acquired if not a.derivation},
    }
    sidecar.write_text(yaml.safe_dump(document, sort_keys=False, width=120), encoding="utf-8")
    return acquired, sidecar


def default_workers() -> int:
    return max(1, min(32, len(os.sched_getaffinity(0))))
