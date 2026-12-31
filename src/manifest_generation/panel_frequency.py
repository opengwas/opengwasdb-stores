"""Give GWAS-SSF files that report no allele frequency the LD panel's (#640).

An Analysis whose source reports no effect-allele frequency cannot pass a MAF
filter or have its phenotype SD estimated, so a Hybrid leaves it out. The owner
decided on 26 December 2026 that such an Analysis takes the frequency of the LD
panel its release is completed against. This writes a copy of each source with
`effect_allele_frequency` filled in, and every other cell as it was.

Each row is matched on the columns a GWAS-SSF reader takes its identity from:
`chromosome`, `base_pair_location`, `effect_allele`, `other_allele`. A SNP
matches a panel variant with the same two alleles, and takes the panel's ALT
frequency or its complement by which of them is the effect allele. An indel
matches only as written, `other_allele` the reference, because the same two
alleles the other way round are another variant. A row the panel does not hold
gets `NA`, and a MAF filter then drops it.

The one other change is strand. In the GWAS Catalog's older layout (`hm_*`
columns) the main columns keep the study's alleles, and a reader drops a SNP
whose alleles are the other strand's. Where the harmoniser found that
(`hm_code` 12 or 13), both main alleles are complemented; the effect stays with
the allele it describes. A palindromic SNP whose strand it could not tell
(`hm_code` 9) gets no panel frequency, since either allele could be the effect's.

Some files that leave `effect_allele_frequency` empty report the study's own
frequency under another name. `--frequency-columns` is a reviewed table of them
(`analysis_id`, `column`, `allele`, `reason`; `allele` is `effect` or `other`,
the one the column describes). Those files take that column and nothing from the
panel. It must agree with the panel (r of at least 0.9 over SNPs that are not
palindromic), or the file is refused: r near -1 is a column on the other allele.

`frequency_source` says on every row where its frequency came from: the panel's
id, `source:<column>`, `reported`, or `NA`. A file that does report a usable
frequency is refused, so no study's own frequency is overwritten or mixed with
the panel's by accident.

`--fill-gaps` is for files that report a frequency on some rows only. Every
frequency a file reports stays as written, 0 and 1 included, and is marked
`reported`; only a row without one takes the panel's. The reported frequencies
must agree with the panel (r of at least 0.9, as above), which also refuses a
file that has none. Reported does not mean measured in the study: some files,
GLGC's and GIANT's among them, give HapMap's or 1000 Genomes' frequencies.

Usage:
    python3 -m manifest_generation.panel_frequency --panel PANEL/EUR \\
        --panel-id OGL-00007 --out-dir DIR [--jobs N] \\
        [--frequency-columns TSV | --fill-gaps] {--inputs TSV | FILE.h.tsv.gz ...}

`--inputs` is a table with `analysis_id` and `source_file` columns. Writes
`<id>.h.tsv.gz`, then `<id>.frequency.json`. A file whose record names the same
input, panel and choice of column is skipped, so a stopped batch is resumed by
running it again. Each job is one gawk process that loads the panel once (about
7 GB and 40 seconds for Pan-UKB EUR) and then takes files from a shared queue.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

#: Raised when the output changes for the same input: a record of another
#: version is not resumed from.
FILLER_VERSION = 1
#: A smaller share of rows on the panel is a file on another assembly.
MIN_MATCHED_FRACTION = 0.5
#: How closely a study's own column must follow the panel to be taken.
MIN_PANEL_CORRELATION = 0.9
COUNTS = (
    "rows", "rows_with_frequency", "rows_on_panel", "snps", "snps_on_panel", "indels",
    "indels_on_panel", "rows_on_panel_maf_1pct", "alleles_complemented", "strand_unknown",
    "correlation_rows", "rows_with_reported_frequency",
)

# One worker. Reads the panel, says `ready`, then answers each job line on stdin
# with one line. A job is: input, output, own column (or empty), complement (0/1),
# the text `frequency_source` holds, fill gaps only (0/1).
WORKER = r"""
function fail(message) { problem = message; return 0 }
function quoted(path) { return "'" path "'" }
function fill(source, sink, own, complement, label, gaps,   \
              read, write, i, n, header, chrom, pos, e, o, f, x, usable, reported, palindrome, D, status) {
  read = bgzip " -dc " quoted(source); write = bgzip " -c -@ 2 > " quoted(sink)
  delete at; delete count; problem = ""; sx = sy = sxx = syy = sxy = 0; r = "NA"
  if ((read | getline header) <= 0) { close(read); return fail("the file is empty") }
  sub(/\r$/, "", header); n = split(header, name, "\t")
  for (i = 1; i <= n; i++) {
    if (name[i] in at) { close(read); return fail("two columns are named " name[i]) }
    at[name[i]] = i }
  if ("frequency_source" in at) { close(read); return fail("the file already has a frequency_source") }
  split("chromosome base_pair_location effect_allele other_allele", need, " ")
  for (i = 1; i <= 4; i++) if (!(need[i] in at)) { close(read); return fail("no " need[i] " column") }
  if (own != "" && !(own in at)) { close(read); return fail("no " own " column") }
  if (!("effect_allele_frequency" in at)) { at["effect_allele_frequency"] = ++n
    header = header OFS "effect_allele_frequency" }
  C = at["chromosome"]; P = at["base_pair_location"]; E = at["effect_allele"]; O = at["other_allele"]
  F = at["effect_allele_frequency"]; S = n + 1; W = own == "" ? 0 : at[own]
  H = "hm_code" in at ? at["hm_code"] : 0; submitted = H && ("hm_effect_allele" in at)
  print header, "frequency_source" | write
  while ((status = (read | getline)) > 0) {
    sub(/\r$/, ""); count["rows"]++
    x = $F; reported = gaps && x ~ /^[0-9.]/
    if (!gaps && x ~ /^[0-9.]/ && x + 0 > 0 && x + 0 < 1) {
      close(read); close(write); return fail("the file reports usable frequencies of its own") }
    chrom = $C; sub(/^[cC][hH][rR]/, "", chrom); if (chrom in alias) chrom = alias[chrom]
    pos = $P; e = toupper($E); o = toupper($O); f = ""
    if (submitted && ($H == 12 || $H == 13) && (e in complement_of) && (o in complement_of)) {
      $E = e = complement_of[e]; $O = o = complement_of[o]; count["alleles_complemented"]++ }
    if (H && $H == 9) count["strand_unknown"]++
    else if (length(e) == length(o)) { count["snps"]++
      if ((x = chrom ":" pos ":" o ":" e) in panel) f = panel[x]
      else if ((x = chrom ":" pos ":" e ":" o) in panel) f = 1 - panel[x]
      if (f != "") count["snps_on_panel"]++
    } else { count["indels"]++
      if ((x = chrom ":" pos ":" o ":" e) in panel) { f = panel[x]; count["indels_on_panel"]++ } }
    if (f != "") { count["rows_on_panel"]++; if (f >= 0.01 && f <= 0.99) count["rows_on_panel_maf_1pct"]++ }
    if (W || reported) {
      x = reported ? $F : $W; usable = x ~ /^[0-9.]/ && x + 0 > 0 && x + 0 < 1
      if (usable && complement) x = sprintf("%.10g", 1 - x)
      palindrome = e o; palindrome = palindrome == "AT" || palindrome == "TA" || palindrome == "CG" || palindrome == "GC"
      if (usable && f != "" && length(e) == length(o) && !palindrome) {
        count["correlation_rows"]++; sx += x; sy += f; sxx += x * x; syy += f * f; sxy += x * f }
      if (!reported) f = usable ? x : ""
    } else if (f != "") f = sprintf("%.9g", f)
    if (reported) { count["rows_with_reported_frequency"]++; count["rows_with_frequency"] += usable; $S = "reported" }
    else if (f == "") { $F = "NA"; $S = "NA" } else { count["rows_with_frequency"]++; $F = f; $S = label }
    print | write
  }
  if (status < 0) fail("the file could not be read")
  if ((status = close(read)) != 0) fail("bgzip -d exited " status "; is the file truncated?")
  if ((status = close(write)) != 0) fail("bgzip exited " status)
  n = count["correlation_rows"]; D = (n * sxx - sx * sx) * (n * syy - sy * sy)
  if (n && D > 0) r = sprintf("%.6f", (n * sxy - sx * sy) / sqrt(D))
  return problem == "" }
BEGIN {
  FS = OFS = "\t"
  split("23 X 24 Y 25 MT 26 MT M MT x X y Y m MT mt MT", pairs, " ")
  for (i = 1; i in pairs; i += 2) alias[pairs[i]] = pairs[i + 1]
  complement_of["A"] = "T"; complement_of["T"] = "A"; complement_of["C"] = "G"; complement_of["G"] = "C"
  while ((status = (getline table < tables)) > 0) {
    if ((getline < table) <= 0 || $1 != "cpra" || $3 != "alt_frequency") {
      print "error", table " is not a CPRA panel block table"; exit 1 }
    # A variant on a block boundary is in both blocks, with one frequency.
    while ((getline < table) > 0) panel[$1] = $3 + 0
    close(table) }
  print "ready", length(panel); fflush()
  ncounts = split(counts, counted, " ")
  while ((getline job < "/dev/stdin") > 0) {
    split(job, field, "\t")
    ok = fill(field[1], field[2], field[3], field[4], field[5], field[6] + 0)
    line = ok ? "ok" : "failed" OFS problem
    if (ok) { line = line OFS r; for (i = 1; i <= ncounts; i++) line = line OFS count[counted[i]] + 0 }
    print line; fflush() } }
"""


class FrequencyError(RuntimeError):
    """A file that was not filled; no record of it is left in the output directory."""


@dataclass(frozen=True)
class OwnColumn:
    """A reviewed column holding the study's own frequency, and the allele it describes."""

    name: str
    complement: bool


@dataclass(frozen=True)
class Panel:
    """One ancestry of a CPRA-native LD panel, and the digest a record names it by."""

    root: Path
    panel_id: str
    tables: tuple[Path, ...]
    sha256: str

    @classmethod
    def load(cls, root: Path, panel_id: str) -> "Panel":
        manifest = root / "cpra_panel.json"
        if not manifest.is_file():
            raise FrequencyError(f"{root} is not one ancestry of a CPRA-native panel: no cpra_panel.json")
        # The manifest records every block table's checksum, so its own names them all.
        blocks = json.loads(manifest.read_text())["cpra_panel"]["blocks"]
        tables = tuple(sorted(root / f"{block}.tsv" for block in blocks))
        if missing := [str(path) for path in tables if not path.is_file()]:
            raise FrequencyError(f"panel block tables are missing: {', '.join(missing[:3])}")
        return cls(root, panel_id, tables, sha256(manifest))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1 << 22):
            digest.update(block)
    return digest.hexdigest()


def analysis_id(path: Path) -> str:
    """The name a file is written under when no table gives one."""
    if not path.name.endswith(".h.tsv.gz"):
        raise FrequencyError(f"{path}: expected a .h.tsv.gz file")
    return path.name.removesuffix(".h.tsv.gz")


@dataclass(frozen=True)
class PanelFill:
    """What the record beside a panel-filled file says: whose frequencies it holds, and whether
    ``--fill-gaps`` kept frequencies of the file's own (opengwasdb ADR 0123; #640)."""

    eaf_source: str
    fill_gaps: bool


def panel_fill(path: Path, sha256: str) -> PanelFill | None:
    """The record beside `path`, with digest `sha256`, when that file was filled from the panel.

    ``None`` for a file with no record, or one filled from its own column under another name.
    A record that names other bytes is refused: the file is not the one it describes.
    """
    suffix = ".h.tsv.gz"
    if not path.name.endswith(suffix):
        return None
    record_path = path.with_name(path.name[: -len(suffix)] + ".frequency.json")
    try:
        text = record_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        record = json.loads(text)
    except ValueError as exc:
        raise FrequencyError(f"{record_path} is not a frequency record: {exc}") from exc
    if not isinstance(record, dict) or record.get("output_sha256") != sha256:
        raise FrequencyError(f"{record_path.name} names other bytes than {path} (sha256 {sha256})")
    if record.get("frequency_source") != record.get("panel_id"):
        return None
    return PanelFill(eaf_source="reference_panel", fill_gaps=record.get("fill_gaps") is True)


def eaf_source(path: Path, sha256: str) -> str:
    """`reference_panel` when `path`, with digest `sha256`, is a file filled from the panel; blank otherwise.

    Filled wholly or, with ``--fill-gaps``, on the rows that reported none (``fill_gaps: true``):
    either way some of its frequencies are the panel's, and the engine has only `study` and
    `reference_panel`, so a partly filled file is `reference_panel` too (#640). Only a wholly
    filled one takes the 1% floor (owner's decision, 27 December 2026; ADR 0046 §8).

    What a release renders as the Analysis's `eaf_source`, where a blank cell is the
    study's own frequencies (opengwasdb ADR 0123). See :func:`panel_fill`.
    """
    fill = panel_fill(path, sha256)
    return fill.eaf_source if fill is not None else ""


def read_inputs(path: Path) -> list[tuple[str, Path]]:
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if missing := {"analysis_id", "source_file"} - set(reader.fieldnames or ()):
            raise FrequencyError(f"{path}: no {', '.join(sorted(missing))} column")
        return [(row["analysis_id"].strip(), Path(row["source_file"].strip())) for row in reader]


def read_frequency_columns(path: Path | None) -> dict[str, OwnColumn]:
    if path is None:
        return {}
    chosen: dict[str, OwnColumn] = {}
    with open(path, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            name, column, allele = (str(row.get(key) or "").strip() for key in ("analysis_id", "column", "allele"))
            if not name or not column or allele not in ("effect", "other") or not str(row.get("reason") or "").strip():
                raise FrequencyError(f"{path}: {name or 'a row'} needs a column, an allele (effect or other) and a reason")
            if name in chosen:
                raise FrequencyError(f"{path}: {name} is listed twice")
            chosen[name] = OwnColumn(column, allele == "other")
    return chosen


class Worker:
    """One gawk process holding the panel, given one file at a time."""

    def __init__(self, panel: Panel, gawk: str, bgzip: str) -> None:
        self._errors = tempfile.TemporaryFile("w+")
        with tempfile.NamedTemporaryFile("w", prefix="panel-tables.", delete=False) as listing:
            listing.writelines(f"{path}\n" for path in panel.tables)
        command = [gawk, "-v", f"tables={listing.name}", "-v", f"bgzip={bgzip}", "-v",
                   f"counts={' '.join(COUNTS)}", WORKER]
        self._process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._errors, text=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        try:
            state, detail = self._answer()
            if state != "ready" or int(detail) == 0:
                raise FrequencyError(f"the panel could not be read: {detail}")
        except BaseException:
            self.close()
            raise
        finally:
            os.unlink(listing.name)

    def _answer(self) -> list[str]:
        assert self._process.stdout is not None
        line = self._process.stdout.readline()
        if not line.endswith("\n"):
            self._errors.seek(0)
            raise FrequencyError(f"gawk stopped: {self._errors.read().strip()[-400:] or 'no diagnostic'}")
        return line.rstrip("\n").split("\t")

    def fill(self, source: Path, sink: Path, own: OwnColumn | None, label: str, gaps: bool = False) -> tuple[float | None, dict[str, int]]:
        cells = (str(source), str(sink), own.name if own else "", str(int(bool(own and own.complement))), label, str(int(gaps)))
        if any(character in cell for cell in cells for character in "\t\n'"):
            raise FrequencyError(f"{source}: a path or column name holds a tab, newline or quote")
        assert self._process.stdin is not None
        try:
            self._process.stdin.write("\t".join(cells) + "\n")
            self._process.stdin.flush()
        except BrokenPipeError:
            pass  # `_answer` reports what gawk said.
        state, *rest = self._answer()
        if state != "ok":
            raise FrequencyError(rest[0])
        return (None if rest[0] == "NA" else float(rest[0])), dict(zip(COUNTS, map(int, rest[1:])))

    def close(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()
        try:
            self._process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        if self._process.stdout is not None:
            self._process.stdout.close()
        self._errors.close()


def _judge(name: str, counts: dict[str, int], r: float | None, own: OwnColumn | None, min_matched: float, gaps: bool) -> None:
    if not counts["rows"]:
        raise FrequencyError("the file holds no variants")
    if counts["rows_on_panel"] < min_matched * counts["rows"]:
        raise FrequencyError(
            f"only {counts['rows_on_panel']} of {counts['rows']} rows are on the panel, under the "
            f"{min_matched:.0%} required; is the file on GRCh38?"
        )
    if (own is not None or gaps) and (r is None or r < MIN_PANEL_CORRELATION):
        raise FrequencyError(
            f"its {own.name if own else 'effect_allele_frequency'} column has r = {r} with the panel, under {MIN_PANEL_CORRELATION}: "
            f"it is not the frequency of the {'allele the table says' if own else 'effect allele'}"
        )


def fill_file(
    name: str, source: Path, out_dir: Path, panel: Panel, worker: Callable[[], Worker],
    own: OwnColumn | None = None, *, min_matched: float = MIN_MATCHED_FRACTION, gaps: bool = False,
) -> dict[str, Any]:
    """Fill one file and return its record; an up-to-date one is not redone."""
    table, record_path = out_dir / f"{name}.h.tsv.gz", out_dir / f"{name}.frequency.json"
    if table.exists() and source.samefile(table):
        raise FrequencyError("the output would replace the source")
    if own and gaps:
        raise FrequencyError("a file takes its own column or has its gaps filled, not both")
    label = f"source:{own.name}" if own else panel.panel_id
    identity = {
        "filler_version": FILLER_VERSION, "frequency_source": label,
        "frequency_allele": "other" if own and own.complement else "effect",
        "panel_id": panel.panel_id, "panel_sha256": panel.sha256,
        "source_file": str(source), "source_sha256": sha256(source), "fill_gaps": gaps,
    }
    if record_path.exists() and table.exists():
        record = json.loads(record_path.read_text())
        record.setdefault("fill_gaps", False)  # Records from before the option.
        if all(record.get(key) == value for key, value in identity.items()):
            return {**record, "skipped": True}
    record_path.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{name}.", dir=out_dir) as directory:
        work = Path(directory)
        r, counts = worker().fill(source, work / table.name, own, label, gaps)
        _judge(name, counts, r, own, min_matched, gaps)
        record = {
            "analysis_id": name, **identity,
            "output_file": str(table), "output_sha256": sha256(work / table.name),
            "output_bytes": (work / table.name).stat().st_size, **counts, "panel_correlation": r,
        }
        (work / record_path.name).write_text(json.dumps(record, indent=2) + "\n")
        # The record last: a table without one is redone, never trusted.
        for path in (table, record_path):
            os.replace(work / path.name, path)
    return record


def fill_all(
    inputs: Sequence[tuple[str, Path]], out_dir: Path, panel: Panel, columns: dict[str, OwnColumn],
    *, jobs: int, gawk: str, bgzip: str, min_matched: float = MIN_MATCHED_FRACTION,
    gaps: bool = False, report: Callable[[str, dict[str, Any] | Exception], None],
) -> int:
    """Fill every file, ``jobs`` at a time, and return how many failed.

    The largest go first, so the batch does not end waiting on one. A worker is
    started only for a file that needs one, and replaced after a failure, which
    may have left its gawk stopped.
    """
    waiting: queue.SimpleQueue[tuple[str, Path]] = queue.SimpleQueue()
    for item in sorted(inputs, key=lambda item: -item[1].stat().st_size if item[1].exists() else 0):
        waiting.put(item)
    lock, failures = threading.Lock(), Counter[str]()

    def run(_index: int) -> None:
        held: list[Worker] = []

        def worker() -> Worker:
            if not held:
                held.append(Worker(panel, gawk, bgzip))
            return held[0]

        try:
            while True:
                try:
                    name, source = waiting.get_nowait()
                except queue.Empty:
                    return
                outcome: dict[str, Any] | Exception
                try:
                    outcome = fill_file(
                        name, source, out_dir, panel, worker, columns.get(name), min_matched=min_matched, gaps=gaps)
                except (FrequencyError, OSError) as exc:
                    outcome = exc
                    if held and held[0]._process.poll() is not None:
                        held.pop().close()
                with lock:
                    failures["failed"] += isinstance(outcome, Exception)
                    report(name, outcome)
        finally:
            for one in held:
                one.close()

    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(run, range(jobs)))
    return failures["failed"]


def _program(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        raise FrequencyError(f"{name} is not on PATH")
    return found


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fill missing GWAS-SSF allele frequencies from an LD panel.")
    parser.add_argument("files", nargs="*", type=Path, help="<analysis id>.h.tsv.gz files")
    parser.add_argument("--inputs", type=Path, help="TSV with analysis_id and source_file")
    parser.add_argument("--panel", required=True, type=Path, help="one ancestry's directory, e.g. PANEL/EUR")
    parser.add_argument("--panel-id", required=True, help="written to frequency_source, e.g. OGL-00007")
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--frequency-columns", type=Path, help="reviewed TSV of the studies' own columns")
    parser.add_argument("--fill-gaps", action="store_true", help="keep the frequencies a file reports; fill only the rest")
    parser.add_argument("--jobs", type=int, default=1, help="files at once; each holds the panel in memory")
    parser.add_argument("--min-matched", type=float, default=MIN_MATCHED_FRACTION)
    args = parser.parse_args(None if argv is None else list(argv))

    if bool(args.files) == bool(args.inputs):
        parser.error("give either files or --inputs")
    if args.fill_gaps and args.frequency_columns:
        parser.error("give either --frequency-columns or --fill-gaps")
    inputs = read_inputs(args.inputs) if args.inputs else [(analysis_id(path), path) for path in args.files]
    if repeated := sorted(name for name, count in Counter(name for name, _path in inputs).items() if count > 1):
        parser.error(f"more than one input for {', '.join(repeated)}")
    columns = read_frequency_columns(args.frequency_columns)
    panel = Panel.load(args.panel, args.panel_id)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    done = Counter[str]()

    def report(name: str, outcome: dict[str, Any] | Exception) -> None:
        done["files"] += 1
        at = f"[{done['files']}/{len(inputs)}] {name}"
        if isinstance(outcome, Exception):
            print(f"{at}: FAILED: {outcome}", file=sys.stderr, flush=True)
            return
        state = "up to date" if outcome.get("skipped") else "filled"
        print(f"{at}: {state} from {outcome['frequency_source']}, {outcome['rows_with_frequency']} of "
              f"{outcome['rows']} rows", flush=True)

    failed = fill_all(
        inputs, args.out_dir, panel, columns, jobs=args.jobs, gawk=_program("gawk"),
        bgzip=_program("bgzip"), min_matched=args.min_matched, gaps=args.fill_gaps, report=report,
    )
    if failed:
        print(f"{failed} of {len(inputs)} files failed", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
