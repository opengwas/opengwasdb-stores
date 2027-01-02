"""Convert GRCh37 GWAS-VCF and plain GWAS-SSF files to GRCh38 GWAS-SSF with bcftools.

The legacy OpenGWAS batches (ieu-a, ieu-b) are GWAS-VCF on GRCh37. An Analysis
joins a GRCh38 Store Release only from a GRCh38 source, and every other source
of those Stores is GWAS-SSF, so the conversion is an acquisition step.

One stream per file:

    bgzip -dc | gawk PACK | bcftools +liftover | bcftools query | gawk UNPACK
      | sort | gawk FINISH | bgzip

PACK writes a sites-only VCF whose ID column carries the source row's own text
(rsid, ES, SE, LP, AF, SS, SI, NC). bcftools therefore lifts positions and
alleles alone: htslib never parses a statistic, which it would hold in 32 bits
and print to six digits, and has no FORMAT column to rewrite. The liftover
plugin checks alleles against both reference sequences, reverse-complements on
a reverse-strand chain block and re-aligns indels, and says which it did
(FLIP, SWAP). UNPACK applies that to the text: where the lift swapped REF and
ALT it negates the effect by its sign character and complements the frequency
to the digits it was written with.

What is written: `other_allele` is always the GRCh38 reference base(s) and
`effect_allele` the alternate, so `hm_code` is 10 (as the source had them) or
11 (swapped by the lift), the two codes whose `other_allele` a GWAS-SSF reader
may take as the reference. `p_value` is 10^-LP, and 0 where LP is `inf` or 999,
the source's spellings of a reported p of 0. `n`, `info`, `n_cases` appear only
where a row of the file has one. `grch37_variant` is the source row's identity.

An authors' own GWAS-SSF file (`.tsv.gz`, no `hm_code`) is read too, where its `other_allele` is the
GRCh37 reference, as REGENIE's and Neale's are: nothing in such a file says so, and the engine drops
the indels of a file that does not. Each row is held to the reference sequence. The few whose effect
allele is the reference are turned round, and a file with more of them than `--max-lost` is refused.
Its p-values are kept as written, or taken from `neg_log_10_p_value`. Some authors write an indel's
alleles as codes (R and D, R and I, or numbers), or leave them blank, which name no sequence: such a file is
refused unless `--max-coded-alleles` allows it, and then those rows are listed as lost, under a reason of their own.
A file whose effect allele may be either one is read with `--effect-either-allele`: the sequence says which
allele of a single-base variant is the reference, and an indel whose two alleles both fit it is listed as lost.

Nothing is filtered: a missing statistic is written `NA`. A row is lost only
where it has no GRCh38 identity, and every one is listed with its reason in
`<id>.lost.tsv.gz`. Rows read must equal rows written plus rows lost, or the
file is refused; so is one that loses more than `--max-lost` of its rows.

Usage:
    python3 -m manifest_generation.gwas_vcf_to_ssf --out-dir DIR [--jobs N] \\
        --grch37 GRCh37.primary.fa --grch38 GRCh38.primary.fa.gz \\
        --chain hg19ToHg38.over.chain.gz  FILE.{vcf,tsv}.gz [FILE ...]

Writes `<id>.h.tsv.gz`, `<id>.lost.tsv.gz` and, last, `<id>.conversion.json`. A
file whose record names the same input, references and converter is skipped, so
a stopped batch is resumed by running it again. `bcftools` needs the liftover
plugin (bioconda `bcftools-liftover-plugin`).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

#: Raised when the output changes for the same input: a record of another
#: version is not resumed from.
CONVERTER_VERSION = 1
MAX_LOST_FRACTION = 0.01
#: What is read: GWAS-VCF, and plain GWAS-SSF whose `other_allele` is the GRCh37 reference.
SUFFIXES = (".vcf.gz", ".tsv.gz", ".tsv")

#: Lost-row reasons that are this module's; the rest are the plugin's own.
NOT_LIFTED_CONTIG = "contig_not_lifted"
NEITHER_REFERENCE = "neither_allele_is_grch38_reference"
NEITHER_SOURCE_REFERENCE = "neither_allele_is_grch37_reference"
OFF_PRIMARY = "lifted_off_primary_contig"
CODED_ALLELES = "alleles_are_codes_not_sequences"
INDEL_FITS_BOTH_WAYS = "indel_reference_unsettled"

#: An effect and a frequency for the other allele, to the digits they were written with.
TURN = r"""
function negated(x) { if (x == "NA" || x == "." || x + 0 == 0) return x
  if (substr(x, 1, 1) == "-") return substr(x, 2)
  return "-" (substr(x, 1, 1) == "+" ? substr(x, 2) : x) }
function complemented(x,   dot) { if (x == "NA" || x == ".") return x
  if (x !~ /^[0-9]*[.]?[0-9]*$/) return sprintf("%.10g", 1 - x)
  dot = index(x, "."); return sprintf("%." (dot ? length(x) - dot : 0) "f", 1 - x) }
"""

PACK = r"""
BEGIN { FS = OFS = "\t"
  print "##fileformat=VCFv4.2"
  while ((getline line < fai) > 0) {
    split(line, c, "\t"); name = c[1]; sub(/^chr/, "", name); known[name] = 1
    print "##contig=<ID=" name ",length=" c[2] ">" }
  print "#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO" }
function die(message) { print "record " n ": " message > "/dev/stderr"; failed = 1; exit 3 }
function cell(tag) { return (tag in at) && at[tag] <= nv ? v[at[tag]] : "." }
/^#/ { next }
{ n++
  if (NF != 10) die("expected 10 columns, one sample, got " NF)
  if (index($5, ",")) die("more than one ALT")
  if (index($3, "|")) die("ID holds the field separator")
  if ($9 != format) {
    format = $9; delete at; nt = split(format, tags, ":")
    for (i = 1; i <= nt; i++) at[tags[i]] = i }
  nv = split($10, v, ":")
  if (cell("EZ") != "." && cell("ES") == ".") die("a z-score with no effect is not converted")
  chrom = $1; sub(/^chr/, "", chrom)
  if (!(chrom in known)) { print chrom, $2, $4, $5, $3, reason > lost; next }
  print chrom, $2, $3 "|" cell("ES") "|" cell("SE") "|" cell("LP") "|" cell("AF") "|" \
    cell("SS") "|" cell("SI") "|" cell("NC"), $4, $5, ".", ".", "." }
END { if (!failed) { print n + 0 > count; close(count); close(lost) } }
"""

#: The same sites-only VCF from a plain GWAS-SSF table whose `other_allele` is the GRCh37 reference.
#: Each row is held to the sequence, one contig in memory at a time: the few whose effect allele is
#: the reference are turned round, and a row neither of whose alleles is it is lost.
PACK_SSF = TURN + r"""
BEGIN { FS = OFS = "\t"
  print "##fileformat=VCFv4.2"
  while ((getline line < fai) > 0) {
    split(line, c, "\t"); name = c[1]; sub(/^chr/, "", name); known[name] = 1
    first[name] = c[3]; bytes[name] = int(c[2] / c[4]) * c[5] + c[2] % c[4]
    print "##contig=<ID=" name ",length=" c[2] ">" }
  print "#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO" }
function die(message) { print "record " n ": " message > "/dev/stderr"; failed = 1; exit 3 }
function load(name,   command) { sequence = ""
  command = "tail -c +" (first[name] + 1) " \"$GRCH37\" | head -c " bytes[name] " | tr -d \"\\n\" | tr a-z A-Z"
  command | getline sequence; close(command); loaded = name
  if (sequence == "") die("no sequence for " name) }
function cell(i,   x) { if (!i) return "."; x = $i
  return x == "" || x == "NA" || x == "NaN" || x == "nan" || x == "#NA" ? "." : x }
{ sub(/\r$/, "") }
NR == 1 { width = NF
  for (i = 1; i <= NF; i++) at[$i] = i
  if ("hm_code" in at) die("a harmonised file is on GRCh38 already")
  split("chromosome base_pair_location effect_allele other_allele beta standard_error", need, " ")
  for (i = 1; i in need; i++) if (!(need[i] in at)) die("no column " need[i])
  p = at["p_value"]; lp = at["neg_log_10_p_value"]; id = at["rsid"] ? at["rsid"] : at["rs_id"]
  if (!p && !lp) die("no p-value column")
  if (at["n"] && at["N"]) die("two sample-size columns, n and N")
  size = at["n"] ? at["n"] : at["N"]
  next }
{ n++
  if (NF != width) die("expected " width " columns, got " NF)
  chrom = $at["chromosome"]; sub(/^chr/, "", chrom)
  if (chrom == "23") chrom = "X"; else if (chrom == "24") chrom = "Y"
  pos = $at["base_pair_location"]; ref = toupper($at["other_allele"]); alt = toupper($at["effect_allele"])
  name = cell(id); if (index(name, "|")) die("the rsid holds the field separator")
  blank = ref ~ /^(NA)?$/ || alt ~ /^(NA)?$/
  if (blank || ref !~ /^[ACGTN]+$/ || alt !~ /^[ACGTN]+$/) {
    if (!allow || !blank && (ref !~ /^([RDI]|[0-9]+)$/ || alt !~ /^([RDI]|[0-9]+)$/))
      die("alleles " ref " and " alt " are not sequences")
    print chrom, pos, ref, alt, name, coded > lost; next }
  if (!(chrom in known)) { print chrom, pos, ref, alt, name, reason > lost; next }
  if (chrom != loaded) load(chrom)
  beta = cell(at["beta"]); eaf = cell(at["effect_allele_frequency"])
  if (substr(sequence, pos, length(ref)) != ref) {
    if (substr(sequence, pos, length(alt)) != alt) { print chrom, pos, ref, alt, name, neither > lost; next }
    text = ref; ref = alt; alt = text; beta = negated(beta); eaf = complemented(eaf); turned++ }
  else if (either && length(ref) != length(alt) && substr(sequence, pos, length(alt)) == alt) {
    print chrom, pos, ref, alt, name, both > lost; next }
  text = lp ? cell(lp) : cell(p); if (!lp && text != ".") text = "p" text
  print chrom, pos, name "|" beta "|" cell(at["standard_error"]) "|" text "|" \
    eaf "|" cell(size) "|" cell(at["info"]) "|.", ref, alt, ".", ".", "." }
END { if (!failed) { print n + 0, turned + 0 > count; close(count); close(lost) } }
"""

UNPACK = TURN + r"""
BEGIN { FS = OFS = "\t"
  for (i = 1; i <= 22; i++) rank[i] = i; rank["X"] = 23; rank["Y"] = 24 }
function na(x) { return x == "." || x == "" ? "NA" : x }
function p_value(lp,   e) { if (substr(lp, 1, 1) == "p") return substr(lp, 2)  # a plain table's own
  if (tolower(lp) == "inf" || lp + 0 >= 999) return "0"
  if (lp !~ /^[+-]?[0-9.]*[0-9][0-9.]*([eE][+-]?[0-9]+)?$/) return "NA"
  if (lp + 0 < 300) return sprintf("%.6g", 10 ^ -lp)
  e = int(lp) + 1; return sprintf("%.6ge-%d", 10 ^ (e - lp), e) }
{ chrom = $1; sub(/^chr/, "", chrom); split($3, v, "|"); split($8, src, ",")
  if ($10 == "-1") { print $6, $7, src[1], src[2], v[1], neither > lost; next }
  if (!(chrom in rank)) { print $6, $7, src[1], src[2], v[1], off > lost; next }
  beta = na(v[2]); eaf = na(v[5]); code = 10
  if ($10 == "1") { beta = negated(beta); eaf = complemented(eaf); code = 11; swapped++ }
  if ($9 == "1") flipped++
  rows++
  if (eaf != "NA") f++
  if (v[6] != ".") n++
  if (v[7] != ".") info++
  if (v[8] != ".") cases++
  print rank[chrom], chrom, $2, $5, $4, beta, na(v[3]), eaf, p_value(v[4]), na(v[1]), \
    na(v[6]), na(v[7]), na(v[8]), code, $6 ":" $7 ":" src[1] ":" src[2] }
END { print rows + 0, f + 0, n + 0, info + 0, cases + 0, swapped + 0, flipped + 0 > count
  close(count); close(lost) }
"""

# `sort` writes nothing before its input ends, so UNPACK's counts are complete
# when the first row arrives here.
FINISH = r"""
BEGIN { FS = OFS = "\t" }
NR == 1 { getline line < count; split(line, c, "\t"); split("n info n_cases", name, " ")
  h = "chromosome\tbase_pair_location\teffect_allele\tother_allele\tbeta\tstandard_error" \
    "\teffect_allele_frequency\tp_value\trsid"
  for (i = 1; i <= 3; i++) if (keep[10 + i] = c[2 + i] > 0) h = h OFS name[i]
  print h, "hm_code", "grch37_variant" }
{ row = $2; for (i = 3; i <= 10; i++) row = row OFS $i
  for (i = 11; i <= 13; i++) if (keep[i]) row = row OFS $i
  print row, $14, $15 }
"""

_QUERY = r"%CHROM\t%POS\t%ID\t%REF\t%ALT\t%SRC_CHROM\t%SRC_POS\t%SRC_REF_ALT\t%FLIP\t%SWAP\n"


class ConversionError(RuntimeError):
    """A file that was not converted; no record of it is left in the output directory."""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1 << 22):
            digest.update(block)
    return digest.hexdigest()


def _environment(bcftools: str) -> dict[str, str]:
    """C collation, and the plugins installed beside `bcftools` unless some are named."""
    env = {**os.environ, "LC_ALL": "C"}
    plugins = Path(bcftools).resolve().parent.parent / "libexec" / "bcftools"
    env.setdefault("BCFTOOLS_PLUGINS", str(plugins))
    return env


@dataclass(frozen=True)
class Tools:
    """The programs a conversion runs, found once."""

    bcftools: str
    bgzip: str
    gawk: str
    version: str

    @classmethod
    def find(cls, bcftools: str | None = None) -> "Tools":
        found = bcftools or shutil.which("bcftools")
        if found is None:
            raise ConversionError("bcftools is not on PATH")
        asked = subprocess.run(
            [found, "+liftover", "--help"], capture_output=True, text=True,
            stdin=subprocess.DEVNULL, env=_environment(found),
        )
        banner = asked.stdout + asked.stderr
        if "Lift over a VCF" not in banner:
            raise ConversionError(
                f"{found} has no liftover plugin (bioconda bcftools-liftover-plugin): {banner.strip()[:300]}"
            )
        paths = {}
        for name in ("bgzip", "gawk"):
            beside = Path(found).parent / name
            path = str(beside) if beside.exists() else shutil.which(name)
            if path is None:
                raise ConversionError(f"{name} is not on PATH")
            paths[name] = path
        engine = subprocess.run([found, "--version"], capture_output=True, text=True, check=True)
        plugin = banner.split("(version ", 1)[-1].split(" ", 1)[0].rstrip(")")
        return cls(found, version=f"{engine.stdout.splitlines()[0]}; liftover plugin {plugin}", **paths)


@dataclass(frozen=True)
class References:
    """The two sequences and the chain, with the digests a record names them by."""

    grch37: Path
    grch38: Path
    chain: Path
    digests: dict[str, str]

    @classmethod
    def load(cls, grch37: Path, grch38: Path, chain: Path) -> "References":
        needed = (grch37, Path(f"{grch37}.fai"), grch38, Path(f"{grch38}.fai"), chain)
        if missing := [str(path) for path in needed if not path.is_file()]:
            raise ConversionError(f"reference not found: {', '.join(missing)}")
        with ThreadPoolExecutor(3) as pool:
            digests = pool.map(sha256, (grch37, grch38, chain))
            names = ("grch37_sha256", "grch38_sha256", "chain_sha256")
            return cls(grch37, grch38, chain, dict(zip(names, digests)))


def _run_pipeline(
    stages: Sequence[tuple[str, list[str]]], output: Path, env: dict[str, str], logs: Path
) -> None:
    """Run ``stages`` joined by pipes into ``output``; any non-zero exit is an error.

    Every exit is judged, not the last alone: a stage that dies closes its pipe,
    and the stages after it end cleanly on the short stream it left.
    """
    running: list[tuple[str, subprocess.Popen[bytes], Path]] = []
    upstream = None
    try:
        with open(output, "wb") as sink:
            for index, (name, command) in enumerate(stages):
                log = logs / f"{index}.err"
                with open(log, "wb") as errors:
                    process = subprocess.Popen(
                        command, stdin=upstream or subprocess.DEVNULL, stderr=errors, env=env,
                        stdout=sink if index == len(stages) - 1 else subprocess.PIPE,
                    )
                running.append((name, process, log))
                if upstream is not None:
                    upstream.close()
                upstream = process.stdout
        codes = [process.wait() for _name, process, _log in running]
    finally:
        for _name, process, _log in running:
            if process.poll() is None:
                process.kill()
                process.wait()
    failed = [
        f"{name} exited {code}: {log.read_text(errors='replace').strip()[-400:] or 'no diagnostic'}"
        for (name, _process, log), code in zip(running, codes)
        if code
    ]
    if failed:
        raise ConversionError("; ".join(failed))


def _lost_rows(work: Path) -> list[tuple[str, ...]]:
    """Every row with no GRCh38 identity: the two gawk stages' and the plugin's rejects."""
    rows: list[tuple[str, ...]] = []
    for name in ("pack.lost", "unpack.lost"):
        if (work / name).exists():
            with open(work / name, encoding="utf-8") as handle:
                rows.extend(tuple(line.rstrip("\n").split("\t")) for line in handle)
    with open(work / "rejected.vcf", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("#"):
                continue
            # `--write-reject` names the reason in FILTER.
            chrom, pos, packed, ref, alt, _qual, reason = line.rstrip("\n").split("\t")[:7]
            rows.append((chrom, pos, ref, alt, packed.split("|", 1)[0], reason))
    return rows


def analysis_id(source: Path) -> str:
    for suffix in SUFFIXES:
        if source.name.endswith(suffix):
            return source.name.removesuffix(suffix)
    raise ConversionError(f"{source}: expected a {' or '.join(SUFFIXES)} file")


def _stages(vcf: Path, work: Path, references: References, tools: Tools, sort_memory: str,
            allow_coded: bool = False, either: bool = False) -> list[tuple[str, list[str]]]:
    def awk(program: str, **variables: object) -> list[str]:
        named = [part for key, value in variables.items() for part in ("-v", f"{key}={value}")]
        return [tools.gawk, *named, program]

    return [
        ("bgzip -d", [tools.bgzip, "-dc", "-@", "2", str(vcf)] if vcf.name.endswith(".gz") else ["cat", str(vcf)]),
        ("gawk pack", awk(PACK if vcf.name.endswith(".vcf.gz") else PACK_SSF, fai=f"{references.grch37}.fai",
                          lost=work / "pack.lost", count=work / "read", reason=NOT_LIFTED_CONTIG,
                          neither=NEITHER_SOURCE_REFERENCE, coded=CODED_ALLELES, allow=int(allow_coded),
                          both=INDEL_FITS_BOTH_WAYS, either=int(either))),
        ("bcftools +liftover", [
            tools.bcftools, "+liftover", "--no-version", "-Ou", "-", "--",
            "-s", str(references.grch37), "-f", str(references.grch38), "-c", str(references.chain),
            "--write-src", "--write-reject", "--reject", str(work / "rejected.vcf"),
        ]),
        ("bcftools query", [tools.bcftools, "query", "-f", _QUERY, "-"]),
        ("gawk unpack", awk(UNPACK, lost=work / "unpack.lost", count=work / "written",
                            neither=NEITHER_REFERENCE, off=OFF_PRIMARY)),
        ("sort", ["sort", "-t", "\t", "-k1,1n", "-k3,3n", "-s", "-S", sort_memory, "-T", str(work)]),
        ("gawk finish", awk(FINISH, count=work / "written")),
        ("bgzip", [tools.bgzip, "-c", "-@", "2"]),
    ]


def _hold_to(max_lost: float, read: int, turned: int, lost: int = 0, reasons: Mapping[str, int] | None = None,
             max_coded: float = 0.0, either: bool = False) -> None:
    """Refuse a file with more rows turned round or lost than `max_lost` allows, converted now or before.

    Rows whose alleles are codes say nothing of the file's build, so they have a limit of their own.
    Nor do indels that fit the sequence both ways, which only a file read with `either` loses.
    """
    if lost and lost == read:
        raise ConversionError(f"none of the {read} rows could be written ({reasons})")
    coded, unsettled = ((reasons or {}).get(reason, 0) for reason in (CODED_ALLELES, INDEL_FITS_BOTH_WAYS))
    if read and coded / read > max_coded:
        raise ConversionError(f"{coded} of {read} rows name their alleles by code, over the {max_coded:.2%} allowed")
    lost, read = lost - coded - unsettled, read - coded - unsettled
    if turned > max_lost * read and not either:
        raise ConversionError(f"the effect allele is the GRCh37 reference on {turned} of {read} rows, over the "
                              f"{max_lost:.2%} allowed: its `other_allele` is not the reference, so nothing says "
                              "which allele an indel's is (--effect-either-allele reads such a file)")
    if lost > max_lost * read:
        raise ConversionError(f"{lost} of {read} rows have no GRCh38 identity ({reasons}), over the {max_lost:.2%} "
                              "allowed; is the file on GRCh37?")


def convert(
    vcf: Path, out_dir: Path, references: References, tools: Tools, *,
    max_lost: float = MAX_LOST_FRACTION, max_coded: float = 0.0, either: bool = False, sort_memory: str = "1G",
) -> dict[str, Any]:
    """Convert one file and return its conversion record; an up-to-date one is not redone."""
    name = analysis_id(vcf)
    table, lost_table = out_dir / f"{name}.h.tsv.gz", out_dir / f"{name}.lost.tsv.gz"
    record_path = out_dir / f"{name}.conversion.json"
    identity = {
        "converter_version": CONVERTER_VERSION, "tools": tools.version, **references.digests,
        "source_file": str(vcf), "source_sha256": sha256(vcf),
    }
    if record_path.exists() and table.exists() and lost_table.exists():
        record = json.loads(record_path.read_text())
        same = record.get("effect_either_allele", False) == either
        if same and all(record.get(key) == value for key, value in identity.items()):
            _hold_to(max_lost, record["rows_read"], record.get("rows_with_effect_on_reference", 0),
                     record["rows_lost"], record["lost_by_reason"], max_coded, either)
            return {**record, "skipped": True}
    record_path.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix=f".{name}.", dir=out_dir) as directory:
        work = Path(directory)
        stages = _stages(vcf, work, references, tools, sort_memory, max_coded > 0, either)
        environment = {**_environment(tools.bcftools), "GRCH37": str(references.grch37)}
        _run_pipeline(stages, work / table.name, environment, work)

        read, turned = (*map(int, (work / "read").read_text().split()), 0)[:2]
        _hold_to(max_lost, read, turned, either=either)
        written, with_eaf, with_n, with_info, with_cases, swapped, flipped = map(
            int, (work / "written").read_text().split("\t"))
        lost = _lost_rows(work)
        reasons = dict(sorted(Counter(row[-1] for row in lost).items()))
        if read == 0:
            raise ConversionError("the file holds no variants")
        if read != written + len(lost):
            raise ConversionError(f"read {read} rows but wrote {written} and lost {len(lost)}")
        _hold_to(max_lost, read, turned, len(lost), reasons, max_coded, either)
        with gzip.open(work / lost_table.name, "wt", encoding="utf-8", compresslevel=6) as handle:
            handle.write("chromosome\tposition\tref\talt\trsid\treason\n")
            handle.writelines("\t".join(row) + "\n" for row in lost)
        record = {
            "analysis_id": name, **identity,
            "output_file": str(table), "output_sha256": sha256(work / table.name),
            "output_bytes": (work / table.name).stat().st_size,
            "rows_read": read, "rows_written": written, "rows_lost": len(lost),
            "lost_by_reason": reasons, "alleles_swapped": swapped, "strand_flipped": flipped,
            "rows_with_frequency": with_eaf, "rows_with_n": with_n,
            "rows_with_info": with_info, "rows_with_n_cases": with_cases,
            **({} if vcf.name.endswith(".vcf.gz") else {"rows_with_effect_on_reference": turned}),
            **({"effect_either_allele": True} if either else {}),
        }
        (work / record_path.name).write_text(json.dumps(record, indent=2) + "\n")
        # The record last: a table without one is redone, never trusted.
        for path in (table, lost_table, record_path):
            os.replace(work / path.name, path)
    return record


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert GRCh37 GWAS-VCF or GWAS-SSF files to GRCh38 GWAS-SSF.")
    parser.add_argument("vcf", nargs="+", type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--grch37", required=True, type=Path, help="indexed FASTA, contigs 1-22, X, Y")
    parser.add_argument("--grch38", required=True, type=Path, help="indexed FASTA, primary contigs")
    parser.add_argument("--chain", required=True, type=Path)
    parser.add_argument("--jobs", type=int, default=1, help="files converted at once")
    parser.add_argument("--max-lost", type=float, default=MAX_LOST_FRACTION)
    parser.add_argument("--max-coded-alleles", type=float, default=0.0,
                        help="the fraction of a GWAS-SSF file's rows whose alleles may be codes (R, D, I or "
                             "numbers), which are listed as lost; default: refuse the file")
    parser.add_argument("--effect-either-allele", action="store_true",
                        help="a GWAS-SSF file whose effect allele may be the reference: turn those rows round, however "
                             "many, and list as lost an indel whose two alleles both fit the sequence")
    parser.add_argument("--bcftools", help="default: the one on PATH")
    args = parser.parse_args(argv)

    if not 0 <= args.max_coded_alleles <= 1:
        parser.error("--max-coded-alleles is a fraction of a file's rows, from 0 to 1")
    names = Counter(analysis_id(path) for path in args.vcf)
    if repeated := sorted(name for name, count in names.items() if count > 1):
        parser.error(f"more than one input for {', '.join(repeated)}")
    tools = Tools.find(args.bcftools)
    references = References.load(args.grch37, args.grch38, args.chain)
    args.out_dir.mkdir(parents=True, exist_ok=True)

    failures = 0
    with ThreadPoolExecutor(args.jobs) as pool:
        futures = {
            pool.submit(convert, path, args.out_dir, references, tools, max_lost=args.max_lost,
                        max_coded=args.max_coded_alleles, either=args.effect_either_allele): path
            for path in args.vcf
        }
        for done, future in enumerate(as_completed(futures), 1):
            name = analysis_id(futures[future])
            try:
                record = future.result()
            except (ConversionError, OSError) as exc:
                failures += 1
                print(f"[{done}/{len(futures)}] {name}: FAILED: {exc}", file=sys.stderr, flush=True)
                continue
            state = "up to date" if record.get("skipped") else "converted"
            print(f"[{done}/{len(futures)}] {name}: {state}, {record['rows_written']} rows, "
                  f"{record['rows_lost']} lost", flush=True)
    if failures:
        print(f"{failures} of {len(futures)} files failed", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
