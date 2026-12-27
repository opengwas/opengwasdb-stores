"""Repair a reviewed GWAS-SSF fault in a new copy, leaving the source untouched.

The reviewed table has exactly ``analysis_id``, ``source_file``, ``repair``,
``n_cases``, ``n_controls``, ``source`` and ``reason``. One row makes one
``<analysis_id>.h.tsv.gz`` and one ``<analysis_id>.repair.json``. The JSON record
holds both checksums, the review evidence and an account of every row.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable, Mapping, Sequence

REPAIR_TOOL_VERSION = "1"
REPAIRS = {"se_from_p": "rounded_se", "per_genotype_sd": "per_genotype_sd", "linear_0_1": "linear_0_1"}
REVIEW_COLUMNS = ("analysis_id", "source_file", "repair", "n_cases", "n_controls", "source", "reason")


class RepairError(ValueError):
    """A reviewed repair or its source cannot be applied without guessing."""


@dataclass(frozen=True)
class ReviewedRepair:
    analysis_id: str
    source_file: Path
    repair: str
    n_cases: str
    n_controls: str
    source: str
    reason: str


class _HashingReader(io.RawIOBase):
    def __init__(self, raw: BinaryIO):
        self.raw, self.digest = raw, hashlib.sha256()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        data = self.raw.read(len(buffer))
        buffer[: len(data)] = data
        self.digest.update(data)
        return len(data)


class _HashingWriter(io.RawIOBase):
    def __init__(self, raw: BinaryIO):
        self.raw, self.digest = raw, hashlib.sha256()

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        self.digest.update(data)
        return self.raw.write(data)


def read_reviewed(path: Path) -> list[ReviewedRepair]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if tuple(reader.fieldnames or ()) != REVIEW_COLUMNS:
            raise RepairError(f"{path}: expected exactly the columns {', '.join(REVIEW_COLUMNS)}")
        rows = [ReviewedRepair(**{**row, "source_file": Path(row["source_file"])}) for row in reader]
    seen: set[str] = set()
    for row in rows:
        if not row.analysis_id or Path(row.analysis_id).name != row.analysis_id:
            raise RepairError(f"{path}: an analysis_id is empty or is not a file name")
        if row.analysis_id in seen:
            raise RepairError(f"{path}: repeated analysis_id {row.analysis_id}; combined repairs are not supported")
        seen.add(row.analysis_id)
        if row.repair not in REPAIRS:
            raise RepairError(f"{row.analysis_id}: unknown repair {row.repair!r}")
        if not row.source.strip() or not row.reason.strip():
            raise RepairError(f"{row.analysis_id}: the review needs a source and a reason")
        if row.repair == "linear_0_1":
            cases, controls = _number(row.n_cases), _number(row.n_controls)
            if not cases > 0 or not controls > 0:
                raise RepairError(f"{row.analysis_id}: linear_0_1 needs positive case and control counts")
    return rows


def _number(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        return math.nan
    return value if math.isfinite(value) else math.nan


def _cells(line: str) -> tuple[list[str], str]:
    ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
    return line[: len(line) - len(ending) if ending else None].split("\t"), ending


def _indexes(header: Sequence[str], required: Iterable[str]) -> dict[str, int]:
    indexes: dict[str, int] = {}
    for name in (*required, "beta", "odds_ratio", "ci_lower", "ci_upper"):
        at = [index for index, cell in enumerate(header) if cell == name]
        if len(at) > 1:
            raise RepairError(f"the header names {name} more than once")
        if at:
            indexes[name] = at[0]
    missing = [name for name in required if name not in indexes]
    if missing:
        raise RepairError(f"the source has no {', '.join(missing)} column")
    return indexes


def _se_from_p(cells: list[str], indexes: Mapping[str, int], counts: dict[str, int]) -> None:
    p = _number(cells[indexes["p_value"]])
    effect = _number(cells[indexes["beta"]]) if "beta" in indexes else math.nan
    if math.isnan(effect) and "odds_ratio" in indexes:
        ratio = _number(cells[indexes["odds_ratio"]])
        effect = math.log(ratio) if ratio > 0 else math.nan
    if p == 0:
        counts["se_retained_p_zero"] += 1
        return
    if not 0 < p < 1:
        counts["se_retained_invalid_p"] += 1
        return
    if math.isnan(effect):
        counts["se_retained_no_effect"] += 1
        return
    if effect == 0:
        counts["se_retained_beta_zero"] += 1
        return
    for name in ("standard_error", "ci_lower", "ci_upper"):
        if name in indexes:
            cells[indexes[name]] = ""
    counts["se_blanked"] += 1


def _refuse_odds_ratio(cells: list[str], indexes: Mapping[str, int], repair: str) -> None:
    beta = _number(cells[indexes["beta"]])
    if math.isnan(beta) and "odds_ratio" in indexes and _number(cells[indexes["odds_ratio"]]) > 0:
        raise RepairError(f"{repair} refuses an effect held as an odds ratio")


def _scale_constant(cells: list[str], indexes: Mapping[str, int], counts: dict[str, int], factor: float) -> None:
    _refuse_odds_ratio(cells, indexes, "linear_0_1")
    for name in ("beta", "standard_error", "ci_lower", "ci_upper"):
        if name in indexes:
            value = _number(cells[indexes[name]])
            if not math.isnan(value):
                cells[indexes[name]] = repr(value * factor)
    counts["rows_scaled"] += 1


def _scale_by_frequency(cells: list[str], indexes: Mapping[str, int], counts: dict[str, int]) -> None:
    _refuse_odds_ratio(cells, indexes, "per_genotype_sd")
    frequency = _number(cells[indexes["effect_allele_frequency"]])
    targets = ("beta", "standard_error", "ci_lower", "ci_upper")
    if not 0 < frequency < 1:
        for name in targets:
            if name in indexes:
                cells[indexes[name]] = ""
        counts["rows_blanked_no_frequency"] += 1
        return
    divisor = math.sqrt(2 * frequency * (1 - frequency))
    for name in targets:
        if name in indexes:
            value = _number(cells[indexes[name]])
            if not math.isnan(value):
                cells[indexes[name]] = repr(value / divisor)
    counts["rows_scaled"] += 1


def repair_file(review: ReviewedRepair, out_dir: Path) -> dict:
    """Write one reviewed repair and its record; never modify its source."""
    source = review.source_file
    output = out_dir / f"{review.analysis_id}.h.tsv.gz"
    record_path = out_dir / f"{review.analysis_id}.repair.json"
    if source.resolve().parent == out_dir.resolve():
        raise RepairError(f"{review.analysis_id}: the output directory would overwrite the input")
    if not source.is_file():
        raise RepairError(f"{review.analysis_id}: source not found: {source}")
    out_dir.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.name + ".partial")
    record_partial = record_path.with_name(record_path.name + ".partial")
    case_fraction = math.nan
    if review.repair == "linear_0_1":
        cases, controls = _number(review.n_cases), _number(review.n_controls)
        case_fraction = cases / (cases + controls)
    counts = dict.fromkeys(
        ("rows_read", "rows_written", "rows_lost", "se_blanked", "se_retained_p_zero",
         "se_retained_beta_zero", "se_retained_invalid_p", "se_retained_no_effect",
         "rows_scaled", "rows_blanked_no_frequency"), 0,
    )
    raw_source: BinaryIO
    raw_output: BinaryIO
    try:
        with source.open("rb") as raw_source, partial.open("wb") as raw_output:
            hashed_source = _HashingReader(raw_source)
            hashed_output = _HashingWriter(raw_output)
            buffered = io.BufferedReader(hashed_source)
            decompressed = gzip.GzipFile(fileobj=buffered) if source.suffix == ".gz" else buffered
            compressed = gzip.GzipFile(filename="", mode="wb", fileobj=hashed_output, mtime=0)
            with io.TextIOWrapper(decompressed, encoding="utf-8", newline="") as lines, \
                    io.TextIOWrapper(compressed, encoding="utf-8", newline="") as sink:
                first = lines.readline()
                if not first:
                    raise RepairError(f"{review.analysis_id}: the source is empty")
                header, header_end = _cells(first)
                required = {
                    "se_from_p": ("standard_error", "p_value"),
                    "per_genotype_sd": ("beta", "standard_error", "effect_allele_frequency"),
                    "linear_0_1": ("beta", "standard_error"),
                }[review.repair]
                indexes = _indexes(header, required)
                if review.repair == "se_from_p" and "beta" not in indexes and "odds_ratio" not in indexes:
                    raise RepairError(f"{review.analysis_id}: the source has neither beta nor odds_ratio")
                sink.write("\t".join(header) + header_end)
                for number, line in enumerate(lines, 2):
                    cells, ending = _cells(line)
                    if len(cells) != len(header):
                        raise RepairError(f"{review.analysis_id}: line {number} has {len(cells)} fields, expected {len(header)}")
                    counts["rows_read"] += 1
                    if review.repair == "se_from_p":
                        _se_from_p(cells, indexes, counts)
                    elif review.repair == "per_genotype_sd":
                        _scale_by_frequency(cells, indexes, counts)
                    else:
                        _scale_constant(cells, indexes, counts, 1 / (case_fraction * (1 - case_fraction)))
                    sink.write("\t".join(cells) + ending)
                    counts["rows_written"] += 1
            record = {
                "analysis_id": review.analysis_id,
                "fault": REPAIRS[review.repair], "repair": review.repair,
                "source": review.source, "reason": review.reason,
                "repair_tool": "manifest_generation.source_repair",
                "repair_tool_version": REPAIR_TOOL_VERSION,
                "source_file": str(source), "source_sha256": hashed_source.digest.hexdigest(),
                "output_file": str(output), "output_sha256": hashed_output.digest.hexdigest(),
                "output_bytes": raw_output.tell(),
                **({"case_fraction": case_fraction} if review.repair == "linear_0_1" else {}), **counts,
            }
        os.replace(partial, output)
        record_partial.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(record_partial, record_path)
        return record
    except Exception:
        partial.unlink(missing_ok=True)
        record_partial.unlink(missing_ok=True)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("reviewed", type=Path)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=1, help="files repaired at once")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    try:
        reviews = read_reviewed(args.reviewed)
        with ThreadPoolExecutor(args.jobs) as pool:
            records = list(pool.map(lambda row: repair_file(row, args.out_dir), reviews))
    except (RepairError, OSError) as error:
        print(f"repair-source: {error}", file=sys.stderr)
        return 2
    print(f"repaired {len(records)} file(s); originals kept")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
