"""Repair a reviewed GWAS-SSF fault in a new copy, leaving the source untouched.

The reviewed table has exactly ``analysis_id``, ``source_file``, ``repair``,
``n_cases``, ``n_controls``, ``source`` and ``reason``. One row makes one
``<analysis_id>.h.tsv.gz`` and one ``<analysis_id>.repair.json``. The JSON record
holds both checksums, the review evidence and an account of every row.

A gawk stream changes only the effect and precision cells. Its input and output
are checksummed in the same stream, so even a genome-wide source is read once
and memory does not grow with its row count.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Sequence

REPAIR_TOOL_VERSION = "3"
REPAIRS = {
    "se_from_p": "rounded_se",
    "se_from_p_single_cohort": "single_cohort_firth_p_with_wald_se",
    "per_genotype_sd": "per_genotype_sd",
    "linear_0_1": "linear_0_1",
    "neff_z_to_log_or": "effect_written_as_z_over_sqrt_2pq_neff",
}
REVIEW_COLUMNS = ("analysis_id", "source_file", "repair", "n_cases", "n_controls", "source", "reason")
COUNT_NAMES = (
    "rows_read", "rows_written", "rows_lost", "se_blanked", "se_retained_p_zero",
    "se_retained_beta_zero", "se_retained_p_one", "se_retained_missing_p",
    "se_retained_invalid_p", "se_retained_no_effect", "rows_scaled",
    "rows_blanked_no_frequency", "intervals_blanked_not_beta_scale",
    "se_retained_multiple_cohorts", "neff_precision_rows",
)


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


def _number(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        return math.nan
    return value if math.isfinite(value) else math.nan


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
        if row.repair in ("linear_0_1", "neff_z_to_log_or"):
            cases, controls = _number(row.n_cases), _number(row.n_controls)
            if not cases > 0 or not controls > 0:
                raise RepairError(f"{row.analysis_id}: {row.repair} needs positive case and control counts")
    return rows


# RT keeps each input row's exact line ending. Assigning only selected fields and printing
# $0 leaves every other cell byte for byte unchanged. Numeric cells use %.17g, enough for a
# double round trip; absent and malformed numeric cells stay absent rather than becoming zero.
AWK = r"""
function numeric(s) {
  if (s ~ /^["']/ || s ~ /["']$/) { print "quoted numeric cells are not supported" > "/dev/stderr"; failed=1; exit 1 }
  return s ~ /^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$/
}
function missing(s) { return s == "" || toupper(s) == "NA" || toupper(s) == "NAN" }
function present(s) { return !missing(s) }
function need(name) { if (!at[name]) { print "the source has no " name " column" > "/dev/stderr"; failed=1; exit 1 } }
function one(name) { if (at[name] == "many") { print "the header names " name " more than once" > "/dev/stderr"; failed=1; exit 1 } }
function scaled(s, factor) { return numeric(s) ? sprintf("%.17g", strtonum(s) * factor) : s }
function refuse_ratio() {
  if (repair !~ /^se_from_p/ && !numeric($at["beta"]) && at["odds_ratio"] && numeric($at["odds_ratio"]) && strtonum($at["odds_ratio"]) > 0) {
    print repair " refuses an effect held as an odds ratio" > "/dev/stderr"; failed=1; exit 1
  }
}
function scale_effects(factor,   beta_valid,se_valid,interval_present,interval_valid,low,high) {
  refuse_ratio()
  beta_valid=numeric($at["beta"]); se_valid=numeric($at["standard_error"]) && strtonum($at["standard_error"]) > 0
  interval_present=at["ci_lower"] && (present($at["ci_lower"]) || present($at["ci_upper"]))
  interval_valid=interval_present && beta_valid && numeric($at["ci_lower"]) && numeric($at["ci_upper"])
  if (interval_valid) {
    low=strtonum($at["ci_lower"]); high=strtonum($at["ci_upper"])
    interval_valid=low < high && low <= strtonum($at["beta"]) && strtonum($at["beta"]) <= high
  }
  if (interval_present && !interval_valid) {
    $at["ci_lower"]=""; $at["ci_upper"]=""; intervals_blanked_not_beta_scale++
  }
  if (!se_valid && !interval_valid) {
    print repair " would leave a row with neither a usable SE nor a beta-scale interval" > "/dev/stderr"; failed=1; exit 1
  }
  $at["beta"]=scaled($at["beta"], factor); $at["standard_error"]=scaled($at["standard_error"], factor)
  if (interval_valid) { $at["ci_lower"]=scaled($at["ci_lower"], factor); $at["ci_upper"]=scaled($at["ci_upper"], factor) }
}
BEGIN { RS="\r?\n"; FS=OFS="\t"; failed=0 }
NR == 1 {
  header_fields=NF
  split("beta odds_ratio standard_error ci_lower ci_upper effect_allele_frequency p_value HetPVal", names, " ")
  for (i=1; i<=NF; i++) for (j in names) if ($i == names[j]) at[names[j]] = (names[j] in at) ? "many" : i
  for (j in names) one(names[j])
  if (repair ~ /^se_from_p/) {
    need("standard_error"); need("p_value")
    if (repair == "se_from_p_single_cohort") need("HetPVal")
    if (!at["beta"] && !at["odds_ratio"]) { print "the source has neither beta nor odds_ratio" > "/dev/stderr"; failed=1; exit 1 }
  } else if (repair == "per_genotype_sd" || repair == "neff_z_to_log_or") {
    need("beta"); need("standard_error"); need("effect_allele_frequency")
  } else { need("beta"); need("standard_error") }
  printf "%s%s", $0, RT; next
}
{
  if (NF != header_fields) { print "line " NR " has " NF " fields, expected " header_fields > "/dev/stderr"; failed=1; exit 1 }
  rows_read++
  if (repair == "se_from_p_single_cohort" && (!numeric($at["HetPVal"]) || strtonum($at["HetPVal"]) != 1)) {
    se_retained_multiple_cohorts++; printf "%s%s", $0, RT; rows_written++; next
  }
  if (repair ~ /^se_from_p/) {
    p_valid = numeric($at["p_value"]); p = p_valid ? strtonum($at["p_value"]) : -1
    effect_valid = at["beta"] && numeric($at["beta"]); effect = effect_valid ? strtonum($at["beta"]) : 0
    if (!effect_valid && at["odds_ratio"] && numeric($at["odds_ratio"]) && strtonum($at["odds_ratio"]) > 0) {
      effect=log(strtonum($at["odds_ratio"])); effect_valid=1
    }
    if (p_valid && p == 0) se_retained_p_zero++
    else if (p_valid && p == 1) se_retained_p_one++
    else if (missing($at["p_value"])) se_retained_missing_p++
    else if (!p_valid || !(p > 0 && p < 1)) se_retained_invalid_p++
    else if (!effect_valid) se_retained_no_effect++
    else if (effect == 0) se_retained_beta_zero++
    else {
      $at["standard_error"]=""; if (at["ci_lower"]) $at["ci_lower"]=""; if (at["ci_upper"]) $at["ci_upper"]=""
      se_blanked++
    }
  } else if (repair == "neff_z_to_log_or") {
    # beta=z/sqrt(2pq*Neff), Neff=4Nk(1-k), is half a log odds.
    # The factor is therefore fixed at 2; Z=beta/SE does not change.
    if (numeric($at["effect_allele_frequency"]) && numeric($at["standard_error"])) {
      p=strtonum($at["effect_allele_frequency"]); se=strtonum($at["standard_error"])
      if (p > 0 && p < 1 && se > 0) { printf "%.17g\n", 2*p*(1-p)*se*se > variances; neff_precision_rows++ }
    }
    scale_effects(2); rows_scaled++
  } else if (repair == "per_genotype_sd") {
    refuse_ratio()
    p_valid = numeric($at["effect_allele_frequency"]); p = p_valid ? strtonum($at["effect_allele_frequency"]) : -1
    if (!p_valid || !(p > 0 && p < 1)) {
      $at["beta"]=""; $at["standard_error"]=""
      if (at["ci_lower"]) $at["ci_lower"]=""; if (at["ci_upper"]) $at["ci_upper"]=""
      rows_blanked_no_frequency++
    } else {
      divisor=sqrt(2*p*(1-p))
      scale_effects(1/divisor)
      rows_scaled++
    }
  } else {
    refuse_ratio()
    scale_effects(factor)
    rows_scaled++
  }
  printf "%s%s", $0, RT; rows_written++
}
END {
  if (failed) exit 1
  print "rows_read=" rows_read+0 > counts
  print "rows_written=" rows_written+0 > counts
  print "rows_lost=0" > counts
  print "se_blanked=" se_blanked+0 > counts
  print "se_retained_p_zero=" se_retained_p_zero+0 > counts
  print "se_retained_beta_zero=" se_retained_beta_zero+0 > counts
  print "se_retained_p_one=" se_retained_p_one+0 > counts
  print "se_retained_missing_p=" se_retained_missing_p+0 > counts
  print "se_retained_invalid_p=" se_retained_invalid_p+0 > counts
  print "se_retained_no_effect=" se_retained_no_effect+0 > counts
  print "rows_scaled=" rows_scaled+0 > counts
  print "rows_blanked_no_frequency=" rows_blanked_no_frequency+0 > counts
  print "intervals_blanked_not_beta_scale=" intervals_blanked_not_beta_scale+0 > counts
  print "se_retained_multiple_cohorts=" se_retained_multiple_cohorts+0 > counts
  print "neff_precision_rows=" neff_precision_rows+0 > counts
}
"""


def _pump(source: Path, destination: BinaryIO, digest, failure: list[Exception]) -> None:
    try:
        with source.open("rb") as raw:
            while block := raw.read(4 << 20):
                digest.update(block)
                destination.write(block)
    except BrokenPipeError:
        pass  # A refused row closes the stream; the process's diagnostic is the useful error.
    except Exception as error:  # reported by the joining thread
        failure.append(error)
    finally:
        try:
            destination.close()
        except BrokenPipeError:
            pass


def _diagnostic(handle: BinaryIO) -> str:
    handle.seek(0)
    return handle.read().decode("utf-8", errors="replace").strip()[-500:]


def _check_neff(review: ReviewedRepair, rows: int, values: Path, work: Path, gawk: str) -> dict[str, float | int]:
    if rows == 0:
        raise RepairError(f"{review.analysis_id}: no usable frequency and SE for the Neff guard")
    sorter = shutil.which("sort")
    if not sorter:
        raise RepairError("neff_z_to_log_or needs sort on PATH")
    sorted_values = work / "neff-variances.sorted.tsv"
    subprocess.run(
        [sorter, "-g", "-S", "64M", "-T", str(work), "-o", str(sorted_values), str(values)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    program = 'NR==int((n+1)/2){a=$1} NR==int(n/2)+1{print (a+$1)/2; exit}'
    median = float(subprocess.check_output([gawk, "-v", f"n={rows}", program, str(sorted_values)], text=True))
    cases, controls = _number(review.n_cases), _number(review.n_controls)
    expected = 4 * cases * controls / (cases + controls)
    observed = 1 / median
    difference = abs(observed - expected) / expected
    if difference > 0.15:
        raise RepairError(
            f"{review.analysis_id}: 1/median(2pq SE^2) is {observed:.6g}, more than 15% "
            f"from 4Nk(1-k) = {expected:.6g}"
        )
    return {
        "neff_precision_rows": rows, "neff_observed": observed,
        "neff_expected": expected, "neff_relative_difference": difference,
    }


def _completed_record(record_path: Path, output: Path) -> dict | None:
    if not record_path.exists():
        return None
    if not output.exists():
        raise RepairError(f"{record_path} records a copy, but {output} is missing")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    digest = hashlib.sha256()
    with output.open("rb") as raw:
        while block := raw.read(4 << 20):
            digest.update(block)
    if record.get("output_sha256") != digest.hexdigest() or record.get("output_bytes") != output.stat().st_size:
        raise RepairError(f"{output} does not match its repair record {record_path}")
    return record


def repair_file(review: ReviewedRepair, out_dir: Path) -> dict:
    """Write one reviewed repair and its record; never modify its source."""
    source = review.source_file
    output = out_dir / f"{review.analysis_id}.h.tsv.gz"
    record_path = out_dir / f"{review.analysis_id}.repair.json"
    if source.resolve().parent == out_dir.resolve():
        raise RepairError(f"{review.analysis_id}: the output directory would overwrite the input")
    if not source.is_file():
        raise RepairError(f"{review.analysis_id}: source not found: {source}")
    gawk, gzip = shutil.which("gawk"), shutil.which("gzip")
    if not gawk or not gzip:
        raise RepairError("repair-source needs gawk and gzip on PATH")
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{review.analysis_id}.", dir=out_dir))
    partial = work / output.name
    counts_path = work / "counts.tsv"
    variances_path = work / "neff-variances.tsv"
    record_partial = work / record_path.name
    case_fraction = math.nan
    factor = ""
    if review.repair in ("linear_0_1", "neff_z_to_log_or"):
        cases, controls = _number(review.n_cases), _number(review.n_controls)
        case_fraction = cases / (cases + controls)
        if review.repair == "linear_0_1":
            factor = format(1 / (case_fraction * (1 - case_fraction)), ".17g")
    processes: list[subprocess.Popen] = []
    errors: list[BinaryIO] = []
    failure: list[Exception] = []
    source_digest, output_digest = hashlib.sha256(), hashlib.sha256()
    try:
        error_files = [tempfile.TemporaryFile() for _ in range(3)]
        errors.extend(error_files)
        decompressor = None
        if source.suffix == ".gz":
            decompressor = subprocess.Popen([gzip, "-dc"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=error_files[0])
            processes.append(decompressor)
            transform_input = decompressor.stdout
        else:
            transform_input = subprocess.PIPE
        transform = subprocess.Popen(
            [gawk, "-v", f"repair={review.repair}", "-v", f"factor={factor}",
             "-v", f"counts={counts_path}", "-v", f"variances={variances_path}", AWK],
            stdin=transform_input, stdout=subprocess.PIPE, stderr=error_files[1],
        )
        processes.append(transform)
        if decompressor is not None:
            assert decompressor.stdout is not None
            decompressor.stdout.close()
        compressor = subprocess.Popen([gzip, "-c"], stdin=transform.stdout, stdout=subprocess.PIPE, stderr=error_files[2])
        processes.append(compressor)
        assert transform.stdout is not None
        transform.stdout.close()
        destination = decompressor.stdin if decompressor is not None else transform.stdin
        assert destination is not None
        pump = threading.Thread(target=_pump, args=(source, destination, source_digest, failure))
        pump.start()
        assert compressor.stdout is not None
        with partial.open("wb") as raw_output:
            while block := compressor.stdout.read(4 << 20):
                output_digest.update(block)
                raw_output.write(block)
        compressor.stdout.close()
        pump.join()
        codes = [process.wait() for process in processes]
        if failure:
            raise failure[0]
        if any(codes):
            details = [_diagnostic(handle) for handle in error_files]
            raise RepairError(f"{review.analysis_id}: {'; '.join(detail for detail in details if detail) or 'a stream process failed'}")
        counts = {}
        for line in counts_path.read_text(encoding="utf-8").splitlines():
            name, value = line.split("=", 1)
            counts[name] = int(value)
        if set(counts) != set(COUNT_NAMES) or counts["rows_read"] != counts["rows_written"]:
            raise RepairError(f"{review.analysis_id}: the repaired row counts do not account for every input row")
        neff_record = _check_neff(review, counts["neff_precision_rows"], variances_path, work, gawk) \
            if review.repair == "neff_z_to_log_or" else {}
        record = {
            "analysis_id": review.analysis_id,
            "fault": REPAIRS[review.repair], "repair": review.repair,
            "source": review.source, "reason": review.reason,
            "repair_tool": "manifest_generation.source_repair",
            "repair_tool_version": REPAIR_TOOL_VERSION,
            "source_file": str(source), "source_sha256": source_digest.hexdigest(),
            "output_file": str(output), "output_sha256": output_digest.hexdigest(),
            "output_bytes": partial.stat().st_size,
            **({"case_fraction": case_fraction} if review.repair in ("linear_0_1", "neff_z_to_log_or") else {}),
            **neff_record, **counts,
        }
        record_partial.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        # Unique staging keeps concurrent writers apart. Only this short publication
        # section is serialized; a matching record is the copy's commit marker.
        with (out_dir / f".{review.analysis_id}.repair.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            completed = _completed_record(record_path, output)
            if completed is not None:
                return completed
            os.replace(partial, output)
            os.replace(record_partial, record_path)
            return record
    except Exception:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        partial.unlink(missing_ok=True)
        counts_path.unlink(missing_ok=True)
        record_partial.unlink(missing_ok=True)
        raise
    finally:
        for handle in errors:
            handle.close()
        counts_path.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)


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
