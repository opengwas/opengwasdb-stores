#!/usr/bin/env python3
"""Tests for X, Y and MT in the HGDP+1kGP LD panel tools (opengwas/opengwasdb#519, ADR 0109).

Run from the repository root:

  python3 tests/ld-panel-ploidy/run_tests.py

Every expected value is a literal or a worked example, never the new code's own output. The
worked example is the engine's (`tests/ld/test_build_ploidy.py`): 771 samples, 386 male (even
index) and 385 female; at record 0, 10 males carry ALT (dosage 2, owner ruling D1: a male's one
copy of non-PAR X is coded 0/2) and 20 females are heterozygous. The ALT allele count is
10 + 20 = 30 over 386 + 2 x 385 = 1,156 copies.
"""
from __future__ import annotations

import contextlib
import csv
import gzip
import io
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools" / "ld-panel"

checks = 0


def check(value: bool, message: str) -> None:
    global checks
    checks += 1
    if not value:
        raise AssertionError(message)


def refuses(call, *needles: str) -> bool:
    """Whether `call()` raises a ValueError (or SystemExit) naming every needle."""
    try:
        call()
    except (ValueError, SystemExit) as exc:
        return all(n in str(exc) for n in needles)
    return False


def usage_error(call, *needles: str) -> bool:
    """Whether `call()` exits through argparse's `error`, which prints to stderr, naming every needle."""
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            call()
    except SystemExit:
        return all(n in err.getvalue() for n in needles)
    return False


def load(name: str):
    """A tool, loaded by file (nothing patches sys.path, #249). The tools import their siblings by bare
    name, so each is registered under it, and a tool loads after the ones it imports."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader
    spec.loader.exec_module(module)
    return module


for _name in ("chromosomes", "scratch", "construct_block", "find_underresolved_blocks", "acquire_hgdp1kgp", "materialize_reference", "verify_block",
              "boundary_ld", "heldout_calibration", "pilot_qc_effect", "run_amr_pilot", "run_panels", "build_amr_panel",
              "compare_eur_imputation", "make_non_autosomal_regions"):
    load(_name)
construct_block, acquire, materialize, run_panels = (sys.modules[n] for n in (
    "construct_block", "acquire_hgdp1kgp", "materialize_reference", "run_panels"))
PLINK2 = shutil.which("plink2")

N = 771
MALES = np.arange(N) % 2 == 0


def sx(codes: list[int]):
    """The engine's `Sexes` of plink SEX codes (1 male, 2 female, 0 unknown)."""
    from opengwasdb.ld.build import alleles
    return alleles.Sexes(tuple(f"S{i}" for i in range(len(codes))), np.array([c == 1 for c in codes]),
                         np.array([c in (1, 2) for c in codes]))


SEXES = sx([1 if male else 2 for male in MALES])


def variants(chrom: str, positions: list[int]) -> list[dict[str, object]]:
    """Records REF T, ALT A, whose dosage counts ALT (A is the canonical effect allele)."""
    return [{"chrom": chrom, "pos": p, "allele1": "T", "allele2": "A", "counted": "A"}
            for p in positions]


# --------------------------------------------------------------------------- 1. acquisition


def test_acquire() -> None:
    check(acquire.DEFAULT_CHROMOSOMES == [str(i) for i in range(1, 23)],
          "acquisition's default chromosomes are 1-22, as on main: X and Y are asked for")
    check(acquire.vcf_name("X") == "gnomad.genomes.v3.1.2.hgdp_tgp.chrX.vcf.bgz"
          and acquire.vcf_name("Y") == "gnomad.genomes.v3.1.2.hgdp_tgp.chrY.vcf.bgz",
          "the chrX and chrY VCF names are formed like an autosome's")
    check([acquire.sex_code(k) for k in ("XY", "XX", "X", "XXY", "XYY", "ambiguous", "", None)]
          == ["1", "2", "0", "0", "0", "0", "0", "0"],
          "XY is male (1), XX female (2), anything else unknown (0)")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        meta = tmp / "meta.tsv.bgz"
        header = ["s", "hgdp_tgp_meta", "high_quality", "gnomad_sex_imputation"]
        rows = [["M1", json.dumps({"population": "P", "project": "HGDP", "genetic_region": "AFR"}), "true",
                 json.dumps({"sex_karyotype": "XY"})],
                ["F1", "", "true", json.dumps({"sex_karyotype": "XX"})],
                ["A1", "", "true", json.dumps({"sex_karyotype": "ambiguous"})],
                ["N1", "", "true", ""]]
        with gzip.open(meta, "wt") as fh:
            fh.write("\t".join(header) + "\n" + "\n".join("\t".join(r) for r in rows) + "\n")
        out = tmp / "cohort_populations.sexed.tsv"
        acquire.labels(meta, out, sexed=True)
        table = list(csv.DictReader(out.open(), delimiter="\t"))
        check([(r["sample"], r["sex_karyotype"], r["sex"]) for r in table]
              == [("M1", "XY", "1"), ("F1", "XX", "2"), ("A1", "ambiguous", "0"), ("N1", "", "0")],
              "the cohort table keeps the karyotype and its plink sex code")
        # A cached table that already carries the sex columns is the cache: the metadata is not read again.
        before = out.read_bytes()
        acquire.labels(tmp / "absent-meta.tsv.bgz", out, sexed=True)
        check(out.read_bytes() == before, "a current cohort table is reused, not regenerated")
        import gc, warnings
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            acquire.labels(tmp / "absent-meta.tsv.bgz", out, sexed=True); gc.collect()
        check(not [w for w in caught if issubclass(w.category, ResourceWarning)], "the cache check closes the file it reads")
        # A table written before #519 has no sex columns, so a marker alone does not make it current.
        out.write_text("sample\tpopulation\tproject\tgenetic_region\thigh_quality\nM1\tP\tHGDP\tAFR\ttrue\n")
        acquire.labels(meta, out, sexed=True)
        check("sex_karyotype" in out.read_text().splitlines()[0] and "XY" in out.read_text(),
              "a cached table without the sex columns is regenerated")
        # Without X or Y, the table is main's: the same name and columns, no sex.
        old = tmp / "cohort_populations.tsv"
        acquire.labels(meta, old)
        check(old.read_text().splitlines()[0] == "sample\tpopulation\tproject\tgenetic_region\thigh_quality",
              "the table of a run without X or Y has main's columns")
    test_acquire_opt_in()


def test_acquire_opt_in() -> None:
    """A bare invocation writes what main wrote; the sexed table only when X or Y is asked for; no identical rewrite."""
    def run(args: list[str], tmp: Path) -> list[str]:
        asked: list[str] = []
        real = (acquire.download, acquire.verify_vcf, acquire.verify_index)
        def download(url, path):
            asked.append(path.name)
            if path.name == acquire.META:
                with gzip.open(path, "wt") as fh:
                    fh.write("s\thgdp_tgp_meta\thigh_quality\tgnomad_sex_imputation\nM1\t\ttrue\t{\"sex_karyotype\": \"XY\"}\n")
            else:
                path.write_text("")
        acquire.download, acquire.verify_vcf, acquire.verify_index = download, lambda p: None, lambda p: None
        argv = sys.argv; sys.argv = ["acquire_hgdp1kgp.py", "--cache", str(tmp), *args]
        try:
            acquire.main()
        finally:
            sys.argv = argv; acquire.download, acquire.verify_vcf, acquire.verify_index = real
        return asked
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        asked = run([], tmp)
        check((tmp / "cohort_populations.tsv").exists() and not (tmp / "cohort_populations.sexed.tsv").exists(),
              "a run without X or Y writes main's cohort table and no sexed one")
        check("sex" not in (tmp / "cohort_populations.tsv").read_text().splitlines()[0], "main's table has no sex column")
        expected = [acquire.META]
        for chromosome in range(1, 23):
            vcf = f"gnomad.genomes.v3.1.2.hgdp_tgp.chr{chromosome}.vcf.bgz"
            expected.extend((vcf, f"{vcf}.tbi"))
        check(asked == expected, "a bare invocation fetches the metadata and exactly the 22 autosomal VCFs and indexes")
        check(not (tmp / "cohort_populations.sexed.tsv.complete").exists(), "no sexed marker either")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        asked = run(["--chromosomes", "1", "X"], tmp)
        check((tmp / "cohort_populations.sexed.tsv").exists() and any("chrX" in n for n in asked),
              "asking for X writes the sexed table and fetches chrX")
        stamped = sorted(p for p in tmp.iterdir() if p.name.endswith(".complete"))
        for p in stamped: os.utime(p, (1e9, 1e9))
        run(["--chromosomes", "1", "X"], tmp)
        check(all(p.stat().st_mtime == 1e9 for p in stamped),
              f"a rerun leaves the .complete markers it would write with the same bytes alone: {[p.name for p in stamped if p.stat().st_mtime != 1e9]}")


# --------------------------------------------------------------------------- 2. membership

MAPPING = ("population\tpanel\tstatus\treason\tsource_regions\n"
           "POP\tAFR\tincluded\tcontinental_panel\tAFR\n")
COHORT_HEAD = "sample\tpopulation\tproject\tgenetic_region\thigh_quality\tsex_karyotype\tsex\n"


def membership(tmp: Path, body: str, *asked: str, head: str = COHORT_HEAD) -> subprocess.CompletedProcess[str]:
    """make_membership on a cohort table; `asked` are the chromosomes passed with --chromosomes (X, Y: sex is needed)."""
    (tmp / "cohort.tsv").write_text(head + body)
    (tmp / "mapping.tsv").write_text(MAPPING)
    return subprocess.run([sys.executable, str(TOOLS / "make_membership.py"), "--cohort", str(tmp / "cohort.tsv"),
                           "--mapping", str(tmp / "mapping.tsv"), "--out", str(tmp / "out"),
                           *(["--chromosomes", *asked] if asked else [])],
                          capture_output=True, text=True)


def test_membership_rewrites_nothing() -> None:
    """#428 writes only new paths: a keep or membership.json that exists is never rewritten to different bytes."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        body = "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\nF1\tPOP\tHGDP\tAFR\ttrue\tXX\t2\n"
        check(membership(tmp, body, "X", "Y").returncode == 0, "a first run writes")
        before = {p.name: p.read_bytes() for p in (tmp / "out").iterdir()}
        for p in (tmp / "out").iterdir(): os.utime(p, (1e9, 1e9))
        os.utime(tmp / "out", (1e9, 1e9))
        check(membership(tmp, body, "X", "Y").returncode == 0 and before == {p.name: p.read_bytes() for p in (tmp / "out").iterdir()},
              "a rerun that gives the same bytes is allowed and changes nothing")
        check(all(p.stat().st_mtime == 1e9 for p in (tmp / "out").iterdir()),
              "a rerun does not rewrite a file with the same bytes: the mtimes stay")
        check((tmp / "out").stat().st_mtime == 1e9, "a no-op membership rerun leaves the directory mtime alone")
        refused = membership(tmp, body + "F2\tPOP\tHGDP\tAFR\ttrue\tXX\t2\n", "X", "Y")
        check(refused.returncode != 0 and "AFR.keep" in refused.stderr and "never rewrites" in refused.stderr,
              f"a run that would change an existing keep is refused: {refused.stderr!r}")
        check(before == {p.name: p.read_bytes() for p in (tmp / "out").iterdir()}, "the refusal leaves every file as it was (no tmp files either)")


def test_membership_opt_in() -> None:
    """Without X or Y a run is main's: no sex files, no sex refusal. With X or Y a table with no sex column is refused."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        done = membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\nA1\tPOP\tHGDP\tAFR\ttrue\tambiguous\t0\n")
        check(done.returncode == 0 and sorted(p.name for p in (tmp / "out").iterdir()) == [f"{a}.keep" for a in ("AFR", "EAS", "EUR")] + ["SAS.keep", "membership.json"],
              f"a bare run writes keeps and membership.json only and does not refuse an unsexed sample: {done.stderr!r}")
        (tmp / "out/AFR.keep").write_text("#IID\nOLD\n")
        check(membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\n").returncode == 0
              and (tmp / "out/AFR.keep").read_text() == "#IID\nM1\n", "a bare run rewrites a changed keep, as on main")
    for asked in (("X",), ("Y",), ("X", "Y")):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            refused = membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\n", *asked,
                                 head="sample\tpopulation\tproject\tgenetic_region\thigh_quality\n")
            check(refused.returncode != 0 and "sex" in refused.stderr and not (tmp / "out/AFR.keep").exists(),
                  f"{asked}: a cohort table with no sex column is refused, and nothing is written: {refused.stderr!r}")


def test_membership() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        done = membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\nF1\tPOP\tHGDP\tAFR\ttrue\tXX\t2\n"
                               "X9\tPOP\tHGDP\tAFR\tfalse\tambiguous\t0\n", "X", "Y")
        check(done.returncode == 0, f"membership failed: {done.stderr}")
        check((tmp / "out/AFR.sex").read_text() == "#IID\tSEX\nM1\t1\nF1\t2\n",
              "the per-ancestry --update-sex file lists the kept samples with 1 male, 2 female")
        check((tmp / "out/AFR.males.keep").read_text() == "#IID\nM1\n",
              "Y is built from a males-only keep file")
        check((tmp / "out/AFR.keep").read_text() == "#IID\nM1\nF1\n", "the keep file is unchanged")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        refused = membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\nA1\tPOP\tHGDP\tAFR\ttrue\tambiguous\t0\n", "X", "Y")
        check(refused.returncode != 0 and "A1" in refused.stderr and "ambiguous" in refused.stderr,
              f"a kept sample that is neither XX nor XY must be refused by name: {refused.stderr!r}")
        check(not (tmp / "out/AFR.keep").exists(), "a refused membership writes no keep file")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        # The XY->1, XX->2 rule lives in acquisition: membership reads the `sex` column it wrote.
        done = membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t2\nF1\tPOP\tHGDP\tAFR\ttrue\tXX\t1\n", "X", "Y")
        check(done.returncode == 0 and (tmp / "out/AFR.sex").read_text() == "#IID\tSEX\nM1\t2\nF1\t1\n",
              "membership writes the cohort's sex column, not its own reading of the karyotype")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        refused = membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t0\n", "X", "Y")
        check(refused.returncode != 0 and "M1" in refused.stderr, "a kept sample whose sex column is 0 is refused")


# --------------------------------------------------------------------------- 3. materialisation


X_VCF = ("##fileformat=VCFv4.2\n##contig=<ID=chrX,length=156040895>\n"
         '##FORMAT=<ID=GT,Number=1,Type=String,Description="GT">\n'
         "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tM1\tM2\tF1\tF2\n"
         "chrX\t100000\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t1/1\t0/1\t0/0\n"
         "chrX\t3000000\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t1/1\t0/1\t0/0\n"
         "chrX\t3000100\t.\tA\tG\t.\tPASS\t.\tGT\t0/0\t0/1\t1/1\t0/1\n"
         "chrX\t155800000\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t0/0\t0/0\t1/1\n")


def test_x_conversion() -> None:
    """plink2 refuses chrX with PAR variants unless --split-par is given, so X is split, its non-PAR
    haploid heterozygous male calls are set missing (ADR 0109 section 13), and its PARs are merged
    back onto X: the PARs end on chrX with their X positions (D3)."""
    if PLINK2 is None:
        print("skipped: plink2 is not on PATH"); return
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "x.vcf").write_text(X_VCF)
        (tmp / "A.keep").write_text("#IID\nM1\nM2\nF1\nF2\n")
        (tmp / "A.males.keep").write_text("#IID\nM1\nM2\n")
        (tmp / "A.sex").write_text("#IID\tSEX\nM1\t1\nM2\t1\nF1\t2\nF2\t2\n")
        out = tmp / "pgen" / "chrX"
        materialize.convert_one(Path(PLINK2), tmp / "x.vcf", tmp / "A.keep", out, 1, 1, 1000,
                                sex=tmp / "A.sex", x_par=True, males=tmp / "A.males.keep")
        pvar = [l.split("\t")[:3] for l in subprocess.run(["zstdcat", str(out) + ".pvar.zst"], capture_output=True, text=True,
                                                          check=True).stdout.splitlines() if not l.startswith("##")]
        check(pvar == [["#CHROM", "POS", "ID"], ["X", "100000", "X:100000:A:G"], ["X", "3000000", "X:3000000:A:G"],
                       ["X", "3000100", "X:3000100:A:G"], ["X", "155800000", "X:155800000:A:G"]],
              f"every variant, PAR included, is on X with its own ID: {pvar}")
        subprocess.run([PLINK2, "--pfile", str(out), "vzs", "--export", "A", "--out", str(tmp / "e")], check=True, capture_output=True)
        raw = [l.split("\t")[1:2] + l.split("\t")[6:] for l in (tmp / "e.raw").read_text().splitlines()[1:]]
        check(raw == [["M1", "1", "NA", "2", "1"], ["M2", "0", "0", "NA", "2"],
                      ["F1", "1", "1", "0", "2"], ["F2", "2", "2", "1", "0"]],
              f"PAR heterozygous males stay, non-PAR ones are set missing: {raw}")
        record = json.loads(Path(str(out) + ".haploid_het.json").read_text())
        check(record["male_non_par_het_calls_set_missing"] == 2,
              f"the two non-PAR male heterozygous calls are counted: {record}")
        check("male_non_par_het_calls_set_missing: 2" in Path(str(out) + ".complete").read_text(),
              "the conversion's receipt names the count")
        check(not list(out.parent.glob("chrX.x?.p*")), "the intermediate filesets are removed (their logs stay)")
    cmd = materialize.conversion_command(Path("plink2"), Path("v"), Path("k"), Path("o"), 50, sex=Path("s"), x_par=True)
    check(cmd[cmd.index("--split-par") + 1] == "hg38", "X is split on hg38's PAR bounds before it is merged back")
    check("--merge-par" in materialize.merge_par_command(Path("plink2"), Path("a"), Path("b"), 1, 1000), "the merge step")
    check("--set-invalid-haploid-missing" in materialize.haploid_command(Path("plink2"), Path("a"), Path("b"), 1, 1000),
          "the haploid step")


def test_materialise_main() -> None:
    """Autosomes and X convert here; Y and MT are `opengwasdb ld convert` invocations, MT after `ld mt-calls`."""
    calls: list[tuple] = []
    argvs: list[list[str]] = []
    real = (materialize.convert_one, materialize.subprocess.run)
    materialize.convert_one = lambda plink2, vcf, keep, out, mac, threads, memory, **kw: calls.append(
        (out.name, keep.name, mac, kw.get("sex") and kw["sex"].name, kw.get("x_par", False), keep.parent.name)) or "ok"

    def fake_run(cmd, *a, **k):
        argvs.append([str(c) for c in cmd])
        if cmd[:3] == ["opengwasdb", "ld", "convert"]:   # the engine's record, which the receipt reads
            Path(f"{cmd[cmd.index('--out') + 1]}.conversion.json").write_text(json.dumps({"inputs": {"keep": "k1"}}))
        return SimpleNamespace(returncode=0)
    materialize.subprocess.run = fake_run
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "source").mkdir(); (root / "members").mkdir()
            for chrom in materialize.CHROMOSOMES:
                (root / "source" / f"{materialize.VCF.format(chrom)}.complete").write_text("")
            (root / "unrelated").mkdir(); (root / "pgen/AFR").mkdir(parents=True)
            (root / "pgen/AFR/chrY.complete").write_text("an earlier conversion")   # not a reason to skip the engine
            (root / "derived").mkdir(); (root / "derived/chrM.hardcalls.vcf.gz.counts.json").write_text("{}")
            argv = sys.argv
            sys.argv = ["materialize_reference.py", "--root", str(root), "--ancestries", "AFR", "--poll-seconds", "0",
                        "--members", str(root / "unrelated"), "--chromosomes", *materialize.CHROMOSOMES,
                        "--panel-dir", str(root / "panel-unrelated"), "--regions", str(root / "regions.new.tsv")]
            try:
                (root / "members" / "AFR.sex").write_text("#IID\tSEX\n")
                check(usage_error(materialize.main, materialize.MT_DENSE), "MT without its dense VCF is refused, naming it, not waited for")
                check(calls == [] and argvs == [], "nothing was converted or called before the refusal")
                (root / "members" / "AFR.sex").unlink()
                (root / "source" / materialize.MT_DENSE).write_text("")
                check(usage_error(materialize.main, "AFR.sex"), "X and Y without the ancestry's sex file are refused before any conversion")
                check(calls == [] and argvs == [], "nothing was converted before the refusal")
                (root / "members" / "AFR.sex").write_text("#IID\tSEX\n")
                materialize.main()
            finally:
                sys.argv = argv
    finally:
        materialize.convert_one, materialize.subprocess.run = real
    by = {c[0]: c for c in calls}
    check("chrY" not in by and "chrMT" not in by, f"Y and MT are not converted by this repo's plink2 commands: {sorted(by)}")
    check(by["chrX"][1:] == ("AFR.keep", 50, "AFR.sex", True, "unrelated"), f"X: the run's keep, sex file, PAR split and merged: {by['chrX']}")
    check(by["chr1"][1:] == ("AFR.keep", 50, None, False, "unrelated"), f"an autosome is converted from the run's keep: {by['chr1']}")
    r, m, p = str(root), f"{root}/members", f"{root}/pgen/AFR"
    check(f"{r}/source/{materialize.VCF.format('Y')}" in sum(argvs, []), "Y's source is the unphased chrY VCF")
    y = [a for a in argvs if a[:4] == ["opengwasdb", "ld", "convert", "Y"]]
    check(y == [["opengwasdb", "ld", "convert", "Y", "--source", f"{r}/source/{materialize.VCF.format('Y')}",
                 "--keep", f"{r}/unrelated/AFR.keep", "--out", f"{p}/chrY", "--panel", "AFR", "--sex", f"{m}/AFR.sex",
                 "--plink2", "plink2", "--threads", "8", "--memory", "32768"]], f"Y is `opengwasdb ld convert` on the full keep: {y}")
    calls_mt = [a for a in argvs if a[:3] == ["opengwasdb", "ld", "mt-calls"]]
    check(calls_mt == [["opengwasdb", "ld", "mt-calls", "--dense", f"{r}/source/{materialize.MT_DENSE}",
                        "--out", f"{r}/derived/chrM.hardcalls.vcf.gz"]], f"MT's hard calls come from `opengwasdb ld mt-calls`: {calls_mt}")
    mt = [a for a in argvs if a[:4] == ["opengwasdb", "ld", "convert", "MT"]]
    check(mt == [["opengwasdb", "ld", "convert", "MT", "--source", f"{r}/derived/chrM.hardcalls.vcf.gz",
                  "--keep", f"{r}/unrelated/AFR.keep", "--out", f"{p}/chrMT", "--panel", "AFR",
                  "--plink2", "plink2", "--threads", "8", "--memory", "32768"]], f"MT converts the hard calls, with no sex file: {mt}")
    check(argvs.index(calls_mt[0]) < argvs.index(mt[0]), "the hard calls are written before MT converts")
    panel = [a for a in argvs if a[1:2] and a[1].endswith("run_panels.py")]
    check(len(panel) == 1 and panel[0][panel[0].index("--members") + 1] == f"{r}/unrelated",
          f"the panel run builds from the keep the conversions used: {panel}")
    materialize_panel = [panel[0][panel[0].index("--reference-root") + 1], panel[0][panel[0].index("--regions") + 1]]
    check(materialize_panel[0] == f"{r}/panel-unrelated" and materialize_panel[1] == f"{r}/regions.new.tsv",
          f"the panel directory and regions file are the ones given, nothing is hard-coded: {materialize_panel}")


def test_materialise_opt_in() -> None:
    """A bare invocation converts the autosomes as on main: no sex file, no dense chrM VCF, no engine conversion."""
    calls: list[str] = []; argvs: list[list[str]] = []
    real = (materialize.convert_one, materialize.subprocess.run)
    materialize.convert_one = lambda plink2, vcf, keep, out, mac, threads, memory, **kw: calls.append(out.name) or "ok"
    materialize.subprocess.run = lambda cmd, *a, **k: argvs.append([str(c) for c in cmd]) or SimpleNamespace(returncode=0)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / "source").mkdir(); (root / "members").mkdir()
            for chrom in materialize.CHROMOSOMES:
                (root / "source" / f"{materialize.VCF.format(chrom)}.complete").write_text("")
            argv = sys.argv
            sys.argv = ["materialize_reference.py", "--root", str(root), "--ancestries", "AFR", "--poll-seconds", "0"]
            try:
                materialize.main()
            finally:
                sys.argv = argv
    finally:
        materialize.convert_one, materialize.subprocess.run = real
    check(sorted(calls) == sorted(f"chr{i}" for i in range(1, 23)), f"a bare run converts chromosomes 1-22 only: {sorted(calls)}")
    check(not [a for a in argvs if a[:2] == ["opengwasdb", "ld"]], "a bare run calls no engine conversion and no mt-calls")
    run = [a for a in argvs if a[1:2] and a[1].endswith("run_panels.py")]
    check(len(run) == 1 and run[0][run[0].index("--reference-root") + 1] == f"{root}/panel"
          and run[0][run[0].index("--regions") + 1] == f"{root}/ld_regions_hg38.tsv", "and builds into <root>/panel from <root>/ld_regions_hg38.tsv, as on main")


def test_ref_check() -> None:
    """The runbooks' before/after check: new entries at named paths pass, even though the root and their parents change;
    any change to an existing entry, or a new entry at an unnamed path, fails."""
    import re
    script = ROOT / "docs/ld-panel-ref-check.sh"
    r2 = re.search(r"export EXCLUDE=(\S+) NEW_OK='([^']+)'", (ROOT / "docs/ld-stores-x-y-mt-runbook.md").read_text())
    check(r2 is not None, "the R2 runbook sets EXCLUDE and NEW_OK")

    def verdict(tree: Path, edit: str, env: str = "") -> tuple[bool, str]:
        checks = tree.parent / "checks"; checks.mkdir(exist_ok=True)
        body = f"""set -euo pipefail
export REF={tree} CHECKS={checks} {env}
source {script}
ref_snapshot before
{edit}
ref_snapshot after
ref_compare"""
        done = subprocess.run(["bash", "-c", body], capture_output=True, text=True)
        return done.returncode == 0, done.stdout + done.stderr

    def tree(tmp: Path) -> Path:
        ref = tmp / "ref"; (ref / "source").mkdir(parents=True); (ref / "members").mkdir()
        (ref / "source/a.vcf").write_text("a"); (ref / "members/AFR.keep").write_text("#IID\nA\n")
        for f in (ref / "source/a.vcf", ref / "members/AFR.keep"): os.utime(f, (1e9, 1e9))
        return ref
    with tempfile.TemporaryDirectory() as tmp:
        ok, out = verdict(tree(Path(tmp)), "mkdir -p $REF/derived $REF/panel-unrelated/AFR; "
                          "echo x > $REF/source/cohort_populations.sexed.tsv; echo y > $REF/derived/chrM.hardcalls.vcf.gz; "
                          "echo z > $REF/panel-unrelated/AFR/b")
        check(ok, f"R1: new entries at named paths pass although the root and `source/` changed: {out}")
    with tempfile.TemporaryDirectory() as tmp:
        ok, out = verdict(tree(Path(tmp)), "mkdir -p $REF/panel-unrelated/AFR; echo z > $REF/panel-unrelated/AFR/b")
        check(ok, f"R1: creating just the excluded panel permits the reference root to change: {out}")
    with tempfile.TemporaryDirectory() as tmp:
        ok, out = verdict(tree(Path(tmp)), "mkdir $REF/panel-unrelated; touch $REF/stray.txt")
        check(not ok and "new, not named by the runbook: stray.txt" in out,
              f"creating the panel does not permit unrelated new entries: {out}")
    with tempfile.TemporaryDirectory() as tmp:
        ok, out = verdict(tree(Path(tmp)), "ln -s source $REF/panel-unrelated")
        check(not ok and "new, not named by the runbook: panel-unrelated" in out,
              f"the exclusion applies only to a directory: {out}")
    with tempfile.TemporaryDirectory() as tmp:
        ok, out = verdict(tree(Path(tmp)), "echo changed > $REF/members/AFR.keep")
        check(not ok and "changed: members/AFR.keep" in out, f"an existing file that changed is named and fails: {out}")
    with tempfile.TemporaryDirectory() as tmp:
        ok, out = verdict(tree(Path(tmp)), "touch -d @1000000000 $REF/source/a.vcf; echo b > $REF/stray.txt")
        check(not ok and "new, not named by the runbook: stray.txt" in out, f"a new entry at an unnamed path fails: {out}")
    with tempfile.TemporaryDirectory() as tmp:
        ok, out = verdict(tree(Path(tmp)), "touch -d @1000000001 $REF/source/a.vcf")
        check(not ok and "changed: source/a.vcf" in out, f"a touched existing file fails: {out}")
    with tempfile.TemporaryDirectory() as tmp:
        exclude, new_ok = r2.groups()
        ok, out = verdict(tree(Path(tmp)), "mkdir -p $REF/hgdp1kgp-v2-AFR-xymt/main; echo s > $REF/hgdp1kgp-v2-AFR-xymt/main/s; "
                          "echo l > $REF/hgdp1kgp-v2-AFR-xymt.log", f"EXCLUDE={exclude} NEW_OK='{new_ok}'")
        check(ok, f"R2: a build's store directory and its .log are new entries at named paths: {out}")


def test_haploid_failure_is_loud() -> None:
    """A conversion the engine CLI fails stops materialisation: no receipt is written."""
    def failing(cmd, check=False, **k):
        if check: raise subprocess.CalledProcessError(2, cmd)
        return SimpleNamespace(returncode=2)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "pgen" / "chrY"
        try:
            materialize.convert_haploid("Y", Path("s"), Path("k"), out, "AFR", Path("x"), "plink2", 1, 1000, run=failing)
        except subprocess.CalledProcessError:
            check(not Path(f"{out}.complete").exists(), "a failed conversion writes no receipt")
        else:
            check(False, "a conversion that exits non-zero is refused")


def test_haploid_failure_with_stale_record() -> None:
    """An earlier conversion's record on disk does not hide a conversion the engine CLI fails."""
    def failing(cmd, check=False, **k):
        if check: raise subprocess.CalledProcessError(2, cmd)
        return SimpleNamespace(returncode=2)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "chrY"
        Path(f"{out}.conversion.json").write_text(json.dumps({"inputs": {"keep": "old"}}))
        Path(f"{out}.complete").write_text("old\n")
        try:
            materialize.convert_haploid("Y", Path("s"), Path("k"), out, "AFR", Path("x"), "plink2", 1, 1000, run=failing)
        except subprocess.CalledProcessError:
            check(Path(f"{out}.complete").read_text() == "old\n", "the old receipt is not rewritten by a failed run")
        else:
            check(False, "a failing conversion is a failure even when an old record exists")


def test_par_boundaries() -> None:
    """plink2's `--split-par hg38` bounds are the engine's `X_PARS` where blocks lie: a male's heterozygous call is kept
    inside a PAR and set missing outside it, at each inner boundary and each PAR's first and last base."""
    if PLINK2 is None:
        print("skipped: plink2 is not on PATH"); return
    from opengwasdb.variants.ploidy import X_PARS
    (a1, b1), (a2, b2) = X_PARS
    # Outside both PARs' ends (a1 - 1 and b2 + 1) plink2 reads the chromosome tips as PAR, and no block holds them.
    positions = [a1, b1, b1 + 1, a2 - 1, a2, b2]
    rows = "".join(f"chrX\t{p}\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t1/1\t0/0\t0/1\n" for p in positions)
    vcf = X_VCF.split("chrX\t100000")[0] + rows
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "x.vcf").write_text(vcf)
        (tmp / "A.keep").write_text("#IID\nM1\nM2\nF1\nF2\n"); (tmp / "A.males.keep").write_text("#IID\nM1\nM2\n")
        (tmp / "A.sex").write_text("#IID\tSEX\nM1\t1\nM2\t1\nF1\t2\nF2\t2\n")
        out = tmp / "pgen" / "chrX"
        materialize.convert_one(Path(PLINK2), tmp / "x.vcf", tmp / "A.keep", out, 1, 1, 1000, sex=tmp / "A.sex",
                                x_par=True, males=tmp / "A.males.keep")
        subprocess.run([PLINK2, "--pfile", str(out), "vzs", "--keep-males", "--export", "A", "--out", str(tmp / "e")],
                       check=True, capture_output=True)
        lines = (tmp / "e.raw").read_text().splitlines()
        m1 = lines[1].split("\t")[6:]
        inside = [a1 <= p <= b1 or a2 <= p <= b2 for p in positions]
        check([v == "1" for v in m1] == inside, f"M1's heterozygous call survives exactly inside X_PARS: {positions} {m1}")


def test_materialise() -> None:
    plink, vcf, keep, sex = Path("plink2"), Path("x.vcf.bgz"), Path("A.keep"), Path("A.sex")
    cmd = materialize.conversion_command(plink, vcf, keep, Path("out"), 50, sex=sex)
    check("--update-sex" in cmd and cmd[cmd.index("--update-sex") + 1] == str(sex), "chrX's conversion carries --update-sex")
    check("--split-par" not in cmd, "only X is split")
    plain = materialize.conversion_command(plink, vcf, keep, Path("out"), 50)
    check("--update-sex" not in plain and "--split-par" not in plain and "--set-invalid-haploid-missing" not in plain,
          "an autosome's command is unchanged")
    check(materialize.CHROMOSOMES == [str(i) for i in range(1, 23)] + ["X", "Y", "MT"],
          "materialisation loops over 1-22, X, Y and MT")
    check("--geno" not in cmd and not hasattr(materialize, "chromosome_mac") and not hasattr(materialize, "HAPLOID_MAC"),
          "this repo holds no Y/MT floor of its own: the engine's conversion applies MAC and completeness")


# --------------------------------------------------------------------------- 4. construct_block


def worked_example() -> tuple[np.ndarray, list[dict[str, object]]]:
    g = np.zeros((N, 2))
    g[np.flatnonzero(MALES)[:10], 0] = 2          # 10 males, one ALT copy each, coded 0/2
    g[np.flatnonzero(~MALES)[:20], 0] = 1         # 20 heterozygous females
    g[np.flatnonzero(~MALES)[:5], 1] = 2          # a second record so the block has an LD structure
    g[np.flatnonzero(MALES)[20:30], 1] = 2
    return g, variants("X", [3_000_000, 3_000_100])


def test_x_copies() -> None:
    g, v = worked_example()
    result = construct_block.construct_block(g, v, sexes=SEXES, mac_threshold=10, component_floor=1)
    row = result.variant_table[0]
    check(abs(row["EAF"] - 30 / 1156) < 1e-12 and row["MAC"] == 30.0,
          f"male non-PAR X weighs half: EAF 30/1156 and MAC 30, got {row['EAF']} and {row['MAC']}")
    check(result.provenance["ploidy"]["zone"] == "X_HEMIZYGOUS"
          and result.provenance["ploidy"]["male_x_coding"] == "0/2", "the block's provenance names its zone")
    # The reference allele is the one counted when the export counts REF (#348): 2 - raw stays right.
    flipped = [dict(x, counted="T") for x in v]
    again = construct_block.construct_block(2 - g, flipped, sexes=SEXES, mac_threshold=10, component_floor=1)
    check(abs(again.variant_table[0]["EAF"] - 30 / 1156) < 1e-12,
          "counting REF gives the same EAF for the canonical allele")
    check(refuses(lambda: construct_block.construct_block(g, v, mac_threshold=10), "sex"),
          "X outside the PARs without sexes is refused")
    bad = g.copy(); bad[0, 0] = 1                  # male 0 heterozygous on a one-copy X
    check(refuses(lambda: construct_block.construct_block(bad, v, sexes=SEXES, mac_threshold=10), "hemizygous"),
          "a heterozygous male call outside the PARs is refused")
    unknown = sx([1 if male else 2 for male in MALES]); unknown.known[3] = False
    check(refuses(lambda: construct_block.construct_block(g, v, sexes=unknown, mac_threshold=10), "sex"),
          "a sample of unknown sex is refused outside the PARs")


def test_x_par_is_diploid() -> None:
    g = np.zeros((N, 2)); g[:30, 0] = 1; g[30:36, 1] = 2
    result = construct_block.construct_block(g, variants("X", [100_000, 100_100]), sexes=SEXES,
                                             mac_threshold=5, component_floor=1)
    first = result.variant_table[0]
    check(abs(first["EAF"] - 30 / (2 * N)) < 1e-12 and first["MAC"] == 30.0,
          "a PAR record is diploid in males too")
    check(result.provenance["ploidy"]["zone"] == "DIPLOID", "a PAR block's zone is diploid")


def test_x_straddle_refused() -> None:
    g = np.zeros((N, 2)); g[:30, 0] = 1; g[30:60, 1] = 1
    check(refuses(lambda: construct_block.construct_block(
        g, variants("X", [2_781_479, 2_781_480]), sexes=SEXES, mac_threshold=5), "pseudoautosomal"),
        "a block across PAR1's boundary is refused")
    check(refuses(lambda: construct_block.construct_block(
        g, variants("X", [155_701_382, 155_701_383]), sexes=SEXES, mac_threshold=5), "pseudoautosomal"),
        "a block across PAR2's boundary is refused")


def test_cli_refuses_straddling_interval() -> None:
    """The requested interval is checked before anything is extracted, whatever variants it holds."""
    def extract(*a, **k): raise AssertionError("extracted before the interval was checked")
    real = construct_block._plink_extract
    construct_block._plink_extract = extract
    argv = sys.argv
    try:
        for start, end in ((2_000_000, 3_000_000), (155_000_000, 156_000_000)):
            sys.argv = ["construct_block.py", "--pfile", "p", "--keep", "k", "--chrom", "chrX", "--start", str(start),
                        "--end", str(end), "--out", "o"]
            check(refuses(construct_block.main, "pseudoautosomal"), f"X:{start}-{end} crosses a PAR boundary and is refused")
    finally:
        construct_block._plink_extract = real; sys.argv = argv


def test_y_and_mt() -> None:
    males = 100
    g = np.zeros((males, 3))
    g[:30, 0] = 2; g[:5, 1] = 2; g[:60, 2] = 2
    result = construct_block.construct_block(g, variants("Y", [3_000_000, 3_000_100, 3_000_200]),
                                             sexes=sx([1] * males), mac_threshold=10, component_floor=1)
    check([(r["BP"], r["EAF"], r["MAC"]) for r in result.variant_table]
          == [(3_000_000, 0.3, 30.0), (3_000_200, 0.6, 40.0)],
          f"Y counts one copy per male: {[(r['BP'], r['EAF'], r['MAC']) for r in result.variant_table]}")
    check(result.provenance["mac_threshold"] == 10 and result.provenance["ploidy"]["zone"] == "Y_MALE",
          "the Y block records its floor and zone")
    check(refuses(lambda: construct_block.construct_block(
        g, variants("Y", [3_000_000, 3_000_100, 3_000_200]), sexes=sx([1] * 99 + [2]), mac_threshold=10), "male"),
        "a female among Y's samples is refused")
    check(refuses(lambda: construct_block.construct_block(
        g, variants("Y", [3_000_000, 3_000_100, 3_000_200]), mac_threshold=10), "sex"),
        "Y without sexes is refused")
    check(refuses(lambda: construct_block.construct_block(
        g, variants("Y", [3_000_000, 3_000_100, 10_001 + 100]), sexes=sx([1] * males), mac_threshold=10), "pseudoautosomal"),
        "a Y record inside a PAR is refused")

    n = 200
    mt = np.zeros((n, 2)); mt[:40, 0] = 2; mt[:100, 1] = 2
    out = construct_block.construct_block(mt, variants("chrM", [100, 200]), mac_threshold=10, component_floor=1)
    check([(r["CHR"], r["SNP"], r["EAF"], r["MAC"]) for r in out.variant_table]
          == [("MT", "MT:100:A:T", 0.2, 40.0), ("MT", "MT:200:A:T", 0.5, 100.0)],
          f"chrM becomes MT and MT is haploid in everyone: {out.variant_table}")
    het = mt.copy(); het[0, 0] = 1
    check(refuses(lambda: construct_block.construct_block(het, variants("MT", [100, 200]), mac_threshold=10), "hemizygous"),
          "a heterozygous MT call is refused")


def test_conversion_provenance() -> None:
    """A Y block's provenance carries the conversion's drop counts (the record's `provenance`, counts and hashes)."""
    drops = {"chromosome": "Y", "records": 813650, "universe": 5708, "site_cut": 2208, "male_cut": 69,
             "incomplete": 2165, "below_mac": 430, "variants": 905, "samples": 264, "keep_sha256": "ab" * 32}
    males = 100
    g = np.zeros((males, 3)); g[:20, 0] = 2; g[:30, 1] = 2; g[:25, 2] = 2
    v = variants("Y", [3_000_000, 3_000_100, 3_000_200])
    check("conversion" not in construct_block.construct_block(g, v, sexes=sx([1] * males), mac_threshold=10).provenance,
          "no conversion record, no key")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        record, keep = tmp / "chrY.conversion.json", tmp / "chrY.keep"
        keep.write_text("#IID\nS0\n"); drops["keep_sha256"] = hashlib.sha256(keep.read_bytes()).hexdigest()
        record.write_text(json.dumps({"chromosome": "Y", "inputs": {"plink2": "x"}, "provenance": drops}))
        check(construct_block.conversion_provenance(record, keep) == drops, "the record's provenance entry is what a block carries")
        other = tmp / "related.keep"; other.write_text("#IID\nS0\nS1\n")
        check(refuses(lambda: construct_block.conversion_provenance(record, other), "effective keep"),
              "a block read from another keep than the conversion's effective one is refused")
        real = (construct_block._plink_extract, construct_block.extracted_sexes)
        construct_block._plink_extract = lambda a, w: (g, v, [f"S{i}" for i in range(males)])
        construct_block.extracted_sexes = lambda w, ids: sx([1] * len(ids))
        argv = sys.argv
        try:
            sys.argv = ["construct_block.py", "--pfile", "p", "--keep", str(keep), "--chrom", "Y", "--start", "2800000",
                        "--end", "3100000", "--out", str(tmp / "blk"), "--mac", "10", "--min-k", "1",
                        "--conversion", str(record)]
            construct_block.main()
        finally:
            construct_block._plink_extract, construct_block.extracted_sexes = real; sys.argv = argv
        written = json.loads((tmp / "blk.provenance.json").read_text())
        check(written["conversion"] == drops and written["ploidy"]["zone"] == "Y_MALE",
              f"the block's provenance holds the conversion's drops: {written.get('conversion')}")


def test_alid_labels() -> None:
    check(construct_block.canonical_alid("chrM", 100, "T", "A") == "MT:100:A:T", "chrM:… becomes MT:…")
    check(construct_block.canonical_alid("chrX", 5, "G", "C") == "X:5:C:G", "chrX is X")
    check(construct_block.canonical_alid("chr1", 5, "G", "C") == "1:5:C:G", "autosomes are as before")


def test_extracted_sexes() -> None:
    def codes(found) -> list[int]:
        return [0 if not k else (1 if m else 2) for m, k in zip(found.male, found.known)]
    with tempfile.TemporaryDirectory() as tmp:
        psam = Path(tmp) / "block.psam"
        psam.write_text("#IID\tSEX\nB\t2\nA\t1\nC\t0\n")
        found = construct_block.extracted_sexes(Path(tmp), ["A", "B", "C"])
        check(found.iids == ("A", "B", "C") and codes(found) == [1, 2, 0], "the psam's SEX column, in id order, as the engine's Sexes")
        check(codes(construct_block.extracted_sexes(Path(tmp), ["Z"])) == [0], "an id the psam lacks is unknown")
        psam.write_text("#FID\tIID\tSEX\n0\tA\t1\n")
        check(codes(construct_block.extracted_sexes(Path(tmp), ["A"])) == [1], "a psam with an FID column reads too")
        psam.write_text("#IID\nA\n")
        check(codes(construct_block.extracted_sexes(Path(tmp), ["A"])) == [0], "no SEX column means unknown")
        check(not hasattr(construct_block, "MALE") and not hasattr(construct_block, "engine_sexes"),
              "the sex codes are the engine's, not restated")


def test_take_sexes_and_single_helpers() -> None:
    sexes = sx([1, 2, 1, 0])                       # the last individual's sex is unknown
    half = construct_block.take_sexes(sexes, np.array([False, False, True, True]))
    check(half.iids == ("S2", "S3") and list(half.male) == [True, False] and list(half.known) == [True, False],
          f"a half keeps its own individuals' male and known flags: {half}")
    check(list(construct_block.take_sexes(sexes, np.array([3])).known) == [False], "an unknown sex stays unknown after slicing")
    check(construct_block.take_sexes(None, np.array([0])) is None, "no sexes slice to none")
    from ld_registry import conversion as registry
    pilot = sys.modules["run_amr_pilot"]
    check(run_panels.sha256_of is registry.sha256_of and pilot.sha256_of is registry.sha256_of
          and sys.modules["build_amr_panel"].sha256_of is registry.sha256_of,
          "one sha256 helper, the registry's")
    check(not hasattr(sys.modules["scratch"], "sha256") and not hasattr(pilot, "sha256")
          and not hasattr(run_panels, "sha256") and not hasattr(construct_block, "sha256")
          and "hashlib" not in vars(construct_block) and "hashlib" not in vars(pilot)
          and "hashlib" not in vars(sys.modules["scratch"]),
          "no second helper and no leftover hashlib import in the LD-panel tools")
    check(refuses(lambda: run_panels.variant_floor("Y", SimpleNamespace(mac=50, maf=None, max_missing=None)), "conversion record"),
          "Y and MT without a conversion record are refused, not asserted")
    check(acquire.COHORT == "cohort_populations.sexed.tsv", "the sexed cohort table has its own name")


def test_lazy_engine_import() -> None:
    """An autosomal block never needs the engine's build package (zarr): importing construct_block does not load it."""
    done = subprocess.run([sys.executable, "-c", "import sys, construct_block; "
                           "sys.exit(any(m.startswith('opengwasdb.ld.build') for m in sys.modules))"],
                          env={**os.environ, "PYTHONPATH": os.pathsep.join([str(TOOLS), os.environ.get("PYTHONPATH", "")])})
    check(done.returncode == 0, "construct_block imports the engine's alleles when a one-copy block needs it, not at import")


# --------------------------------------------------------------------------- 4b. the AMR members, the gates

def test_freeze_members() -> None:
    amr = load("build_amr_panel")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp); cand, members = tmp / "c", tmp / "m"; cand.mkdir()
        (cand / "AMR.keep").write_text("#IID\nA\n"); (cand / "membership.json").write_text("{}")
        (cand / "AMR.males.keep").write_text("#IID\nA\n")
        check(refuses(lambda: amr.freeze_membership(cand, members, ["1", "X"]), "AMR.sex"),
              "X without the sex file is refused before anything is frozen")
        check(not (members / "AMR.keep.sha256").exists(), "a refused freeze leaves no frozen hash")
        check(amr.freeze_membership(cand, members, ["1", "22"]) == hashlib.sha256(b"#IID\nA\n").hexdigest(),
              "an autosome-only run needs no sex file, and its hash is the keep file's, as before")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp); cand, members = tmp / "c", tmp / "m"; cand.mkdir()
        (cand / "AMR.keep").write_text("#IID\nA\n"); (cand / "AMR.sex").write_text("#IID\tSEX\nA\t1\n")
        check(refuses(lambda: amr.freeze_membership(cand, members, ["1", "X"]), "AMR.males.keep"),
              "X without the males' keep is refused before any conversion, not after the chrX pass")
        (cand / "AMR.males.keep").write_text("#IID\nA\n")
        amr.freeze_membership(cand, members, ["1", "X"])
        check((members / "AMR.sex").exists() and (members / "AMR.males.keep").exists(), "the sex file and the males' keep are frozen with the keep")
        for path in members.iterdir():
            os.utime(path, (1e9, 1e9))
        amr.freeze_membership(cand, members, ["1", "X"])
        check(all(path.stat().st_mtime == 1e9 for path in members.iterdir()),
              "resuming the AMR build leaves identical frozen files in place")
        (cand / "AMR.sex").write_text("#IID\tSEX\nA\t2\n")
        check(refuses(lambda: amr.freeze_membership(cand, members, ["1", "X"]), "AMR.sex"),
              "a sex file that differs from the frozen one is refused")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp); cand = tmp / "c"; cand.mkdir()
        (cand / "AMR.keep").write_text("#IID\nA\n")
        check(refuses(lambda: amr.freeze_membership(cand, tmp / "m", ["Y"]), "AMR.sex"), "Y needs the sex file")
        amr.freeze_membership(cand, tmp / "m", ["MT"])
        check((tmp / "m" / "AMR.keep").exists(), "MT needs the keep alone")


def test_amr_haploid() -> None:
    """The AMR build's Y and MT go through the engine conversion, and its receipt, dense-VCF refusal and preflight say so."""
    amr = load("build_amr_panel"); pilot = sys.modules["run_amr_pilot"]
    argvs: list[list[str]] = []
    def run(cmd, **k):
        argvs.append([str(c) for c in cmd])
        Path(f"{cmd[cmd.index('--out') + 1]}.conversion.json").write_text(json.dumps({"inputs": {"keep": "k"}, "provenance": {"variants": 94}}))
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp); out, source, members = tmp / "out", tmp / "source", tmp / "members"
        for chrom in ("Y", "MT"): amr.convert_haploid_amr(chrom, source, out, members, 4, 16000, run)
        y, mt = argvs
        check(y[:4] == ["opengwasdb", "ld", "convert", "Y"] and y[y.index("--sex") + 1] == f"{members}/AMR.sex"
              and y[y.index("--keep") + 1] == f"{members}/AMR.keep" and y[y.index("--panel") + 1] == "AMR"
              and y[y.index("--out") + 1] == f"{out}/pgen/AMR/chrY", f"Y: the frozen keep and sex file: {y}")
        check("--sex" not in mt and mt[mt.index("--source") + 1] == f"{out}/{materialize.MT_CALLS}", f"MT: the hard calls, no sex file: {mt}")
        got = amr.conversion_receipt(out, ["Y", "MT"])
        check(got["haploid_conversion"] == {"Y": {"variants": 94}, "MT": {"variants": 94}} and got["conversion"] == {},
              f"the receipt carries the engine's drops for Y and MT: {got}")
        check(refuses(lambda: amr.require_dense(source, ["1", "MT"]), materialize.MT_DENSE) and amr.require_dense(source, ["1", "X"]) is None,
              "MT without its dense VCF is refused, naming it; no MT, no check")
        # preflight reads MT's members from the dense VCF's header
        source.mkdir(); (source / materialize.MT_DENSE).write_text("x")
        real = pilot.subprocess.run
        pilot.subprocess.run = lambda cmd, **k: SimpleNamespace(stdout="A\nB\n", returncode=0)
        try:
            ok = pilot.preflight_sources(source, ["MT"], ["A", "B"])
            check(ok["MT"]["all_members_in_header"] is True, "MT's members are in the dense VCF's header")
            check(refuses(lambda: pilot.preflight_sources(source, ["MT"], ["A", "Z"]), "Z"),
                  "a member missing from the dense VCF is refused, as for the other chromosomes")
        finally:
            pilot.subprocess.run = real


def test_stale_haploid_block_refused() -> None:
    """A reused Y or MT block must come from the conversion on disk: a reconverted fileset makes it stale."""
    row = "ancestry\tchr\tstart\tend\nAFR\tY\t2781480\t56887902\n"
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp); g, m, panel = tmp / "pgen", tmp / "keep", tmp / "panel"
        (g / "AFR").mkdir(parents=True); m.mkdir(); (panel / "AFR/Y").mkdir(parents=True)
        (m / "AFR.keep").write_text("#IID\nA\n")
        record = {"inputs": {"keep": hashlib.sha256((m / "AFR.keep").read_bytes()).hexdigest()},
                  "provenance": {"mac_min": 10, "keep_sha256": "e" * 64, "samples": 264}}
        (g / "AFR/chrY.conversion.json").write_text(json.dumps(record))
        block = panel / "AFR/Y/2781480-56887902"
        block.with_suffix(".tsv").write_text("CHR\tREF\tALT\nY\tA\tG\n"); block.with_suffix(".ldeig.npz").write_bytes(b"x")
        def provenance(conversion) -> None:
            block.with_suffix(".provenance.json").write_text(json.dumps(
                {"n_variants_retained": 1, "components_retained": 1, "mac_threshold": 10, "maf_threshold": None,
                 "max_missing_rate": 0.0, "alid_collision_rule": "keep_highest_maf", "conversion": conversion}))
        (tmp / "regions.tsv").write_text(row)
        argv = sys.argv
        sys.argv = ["run_panels.py", "--genotype-root", str(g), "--reference-root", str(panel), "--regions", str(tmp / "regions.tsv"),
                    "--members", str(m), "--ancestries", "AFR"]
        try:
            provenance({"mac_min": 10, "keep_sha256": "0" * 64, "samples": 771})     # built from the related keep
            check(usage_error(run_panels.main, "another conversion"), "a Y block built from an older conversion is refused")
            provenance(record["provenance"])
            run_panels.main.__globals__["gate_panel"], real = (lambda *a, **k: None), run_panels.gate_panel
            try:
                check(run_panels.main() == 0, "a block from the current conversion is reused")
            finally:
                run_panels.gate_panel = real
        finally:
            sys.argv = argv


def x_fixture(n: int = 300, count: int = 40, seed: int = 519) -> tuple[np.ndarray, list[dict[str, object]], object]:
    """Non-PAR X dosages in four LD groups: a male is coded 0 or 2 (ruling D1), a female 0, 1 or 2."""
    rng = np.random.default_rng(seed)
    male = np.arange(n) % 2 == 0
    def draw() -> np.ndarray:
        return np.where(male, 2.0 * rng.binomial(1, .4, n), rng.binomial(2, .4, n).astype(float))
    latent = [draw() for _ in range(4)]
    columns = []
    for j in range(count):
        column = latent[j % 4].copy(); noise = rng.random(n) < .1
        column[noise] = draw()[noise]; columns.append(column)
    return (np.column_stack(columns), variants("X", [3_000_000 + 100 * j for j in range(count)]),
            sx([1 if m else 2 for m in male]))


def test_gates_take_sexes() -> None:
    """#428's gate runs verify_block, boundary_ld and heldout_calibration on every block, X and Y included."""
    verify = load("verify_block")
    boundary = load("boundary_ld")
    calibration = load("heldout_calibration")
    g, v, sexes = x_fixture()
    result = construct_block.construct_block(g, v, sexes=sexes, mac_threshold=5, component_floor=5)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "AMR" / "X" / "3000000-3003900"
        construct_block._atomic_outputs(base, result)
        report = verify.verify_block(base, g, v, thresh=.9, sexes=sexes)
        check(report["failures"] == [], f"a correct non-PAR X block passes verification: {report['failures']}")
        check("binding" in verify.verify_block(base, g, v, thresh=.9)["failures"],
              "without sexes a non-PAR X block cannot be bound to its genotypes")
        table = base.with_suffix(".tsv")
        text = table.read_text().splitlines(keepends=True)
        header = text[0].rstrip("\n").split("\t"); eaf = header.index("EAF")
        fields = text[1].rstrip("\n").split("\t"); fields[eaf] = "0.5"; text[1] = "\t".join(fields) + "\n"
        table.write_text("".join(text))
        check("eaf" in verify.verify_block(base, g, v, thresh=.9, sexes=sexes)["failures"], "a wrong EAF is caught on X")
    # The EAF the gates compare against counts allele copies: the engine's worked example, 30/1156.
    wg, wv = worked_example()
    wrows = construct_block.construct_block(wg, wv, sexes=SEXES, mac_threshold=10, component_floor=1).variant_table
    _, freq = construct_block.standardised_ea_dosages(wg, wv, wrows, sexes=SEXES)
    check(abs(freq[0] - 30 / 1156) < 1e-12, f"standardised_ea_dosages counts allele copies on X: {freq[0]}")
    out = boundary.cross_boundary_ld(g, v, 3_002_000, maf_threshold=.05, sexes=sexes)
    check(out["n_left"] > 0 and out["n_right"] > 0 and out["max_r2"] is not None, f"the boundary measure runs on X: {out}")
    check(refuses(lambda: boundary.cross_boundary_ld(g, v, 3_002_000, maf_threshold=.05), "sex"),
          "the boundary measure refuses a non-PAR X block without sexes")
    done = calibration.calibrate_block(g, v, ["POP"] * len(g), maf_threshold=.05, replicates=2, component_floor=5,
                                       seed=3, sexes=sexes)
    check("skipped" not in done and done["n_train"] + done["n_test"] == len(g), "the held-out calibration runs on X")


# --------------------------------------------------------------------------- 5. sorting


def test_sorting() -> None:
    amr = load("build_amr_panel")
    check(amr.ordered_chromosomes([{"chr": c} for c in ("X", "10", "2", "MT", "Y", "1")])
          == ["1", "2", "10", "X", "Y", "MT"], "chromosomes sort 1-22, X, Y, MT")
    check(amr.DEFAULT_CHROMOSOMES == [str(i) for i in range(1, 23)], "the AMR default is the autosomes, as before: X, Y and MT are asked for")
    pin = load("pin_production_regions")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        production = tmp / "EUR"
        names = []
        for chrom in range(1, 23):
            for i in range(1357 // 22 + (1 if chrom <= 1357 % 22 else 0)):
                names.append((str(chrom), 1000 * i + 1, 1000 * i + 900))
        check(len(names) == 1357, "the fixture holds 1,357 autosomal blocks")
        for chrom, start, end in names:
            (production / chrom).mkdir(parents=True, exist_ok=True)
            (production / chrom / f"{start}-{end}.tsv").write_text("")
        (tmp / "candidate.tsv").write_text(
            "chr\tstart\tend\tancestry\n1\t1\t9\tAFR\nX\t3000000\t4000000\tAFR\n"
            "X\t3000000\t4000000\tEUR\n1\t1\t9\tEUR\n")
        done = subprocess.run([sys.executable, str(TOOLS / "pin_production_regions.py"), "--candidate",
                               str(tmp / "candidate.tsv"), "--production-eur", str(production),
                               "--out", str(tmp / "out.tsv")], capture_output=True, text=True)
        check(done.returncode == 0, f"pin_production_regions failed: {done.stderr}")
        rows = list(csv.DictReader((tmp / "out.tsv").open(), delimiter="\t"))
        eur = [(r["chr"], r["start"]) for r in rows if r["ancestry"] == "EUR"]
        check(len(eur) == 1358 and eur[-1] == ("X", "3000000"),
              "the production tree replaces the autosomal EUR rows; a chromosome it lacks keeps its candidate rows, after 22")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "EUR" / "foo").mkdir(parents=True); (tmp / "EUR" / "foo" / "1-9.tsv").write_text("")
        (tmp / "candidate.tsv").write_text("chr\tstart\tend\tancestry\n1\t1\t9\tAFR\n")
        bad = subprocess.run([sys.executable, str(TOOLS / "pin_production_regions.py"), "--candidate", str(tmp / "candidate.tsv"),
                              "--production-eur", str(tmp / "EUR"), "--out", str(tmp / "o.tsv")], capture_output=True, text=True)
        check(bad.returncode != 0 and "unexpected production block name" in bad.stderr,
              f"a production directory that is no canonical chromosome is refused: {bad.stderr[-200:]!r}")
    comparison = load("compare_eur_imputation")
    original = (comparison.store_rows, comparison.panel_alids)
    comparison.store_rows = lambda store, chrom, block: {f"X:{i}:A:G": i for i in range(1, 11)}
    comparison.panel_alids = lambda root, chrom, block, **kw: {f"X:{i}:A:G" for i in range(1, 11)}
    try:
        held, total = comparison.held_out_alids(Path("s"), {"p": Path("p")}, "X", "1-10", .2, 7,
                                                indels_reference_first=True)
    finally:
        comparison.store_rows, comparison.panel_alids = original
    check(total == 10 and len(held) == 2, "X holds out alleles without a crash")


# --------------------------------------------------------------------------- 6. the blocks generator

GENERATOR = ROOT / "resources/reference-resources/hgdp1kgp-hg38-ld/ld_regions_non_autosomal_hg38.tsv"
#: sha256 of the committed generator output (checked against the file, and, when the genetic map
#: is on disk, against a fresh run of the generator).
GENERATOR_SHA256 = "79009f45c1800f45351bd2576a09a9801619de61221c9d5ed65b21a2c6ac8716"
#: PAR1 as 16 blocks of about equal panel-row counts (opengwas/opengwasdb#428, the PAR1 split experiment,
#: owner ruling 6 Dec 2026): literals, copied from the experiment's report, not from the generator.
PAR1_BLOCKS = [("X", 10_001, 383_706), ("X", 383_707, 507_527), ("X", 507_528, 636_280), ("X", 636_281, 763_493),
               ("X", 763_494, 911_972), ("X", 911_973, 1_045_739), ("X", 1_045_740, 1_173_719), ("X", 1_173_720, 1_318_154),
               ("X", 1_318_155, 1_443_631), ("X", 1_443_632, 1_602_448), ("X", 1_602_449, 1_737_176), ("X", 1_737_177, 1_889_007),
               ("X", 1_889_008, 2_225_262), ("X", 2_225_263, 2_423_410), ("X", 2_423_411, 2_599_768), ("X", 2_599_769, 2_781_479)]
MAP = Path("/data/opengwasdb/reference/genetic-map/eagle-hapmap2-hg38/original/genetic_map_hg38_withX.txt.gz")


def test_generator() -> None:
    from opengwasdb.variants.ploidy import span_zone
    gen = load("make_non_autosomal_regions")
    # A synthetic map: 1 cM/Mb everywhere, with a recombination peak every 1.5 Mb.
    positions = np.arange(233_451, 156_005_413, 10_000)
    rate = np.where(positions % 1_500_000 < 20_000, 40.0, 1.0)
    cm = np.concatenate([[0.0], np.cumsum(rate[:-1] * np.diff(positions) / 1e6)])
    blocks = gen.non_autosomal_blocks(positions, cm)
    x = [b for b in blocks if b[0] == "X"]
    check(blocks[:16] == PAR1_BLOCKS, f"PAR1 is the 16 frozen blocks of #428, in order: {blocks[:16]}")
    check(all(a[2] + 1 == b[1] for a, b in zip(PAR1_BLOCKS, PAR1_BLOCKS[1:])),
          "PAR1's blocks tile it with no gap and no shared position")
    check(blocks[-1][0] == "MT" and ("X", 155_701_383, 156_030_895) in blocks and ("Y", 2_781_480, 56_887_902) in blocks
          and ("MT", 1, 16_569) in blocks, "PAR2, Y and MT are one block each")
    check(sum(1 for b in blocks if b[0] == "Y") == 1 and sum(1 for b in blocks if b[0] == "MT") == 1
          and sum(1 for b in x if b[1] == 10_001) == 1 and sum(1 for b in x if b[2] == 156_030_895) == 1
          and sum(1 for b in x if b[1] >= 155_701_383) == 1,
          "no chromosome or PAR2 is split, and PAR1 starts once")
    for chrom, start, end in x:
        span_zone(chrom, start, end)        # raises when a block crosses a PAR boundary
    non_par = [b for b in x if b[1] > 2_781_479 and b[2] < 155_701_383]
    check(non_par[0][1] == 2_781_480 and non_par[-1][2] == 155_701_382, "non-PAR blocks tile X outside the PARs")
    check(all(a[2] == b[1] for a, b in zip(non_par, non_par[1:])), "adjacent blocks share their boundary position")
    check(any(b[2] == gen.CENTROMERE_CUT for b in non_par), "the centromere is a boundary")
    check(all(b[1] < b[2] for b in blocks), "every block has positive length")
    check(75 <= len(non_par) <= 95, f"about 85 non-PAR blocks on a map of this length, got {len(non_par)}")

    from opengwasdb.variants.ploidy import X_PARS, Y_PARS
    check((gen.PAR1, gen.PAR2) == X_PARS and gen.Y_MALE_SPECIFIC == (Y_PARS[0][1] + 1, Y_PARS[1][0] - 1),
          "the PARs and Y's male-specific span come from the engine's ploidy bounds, not copies")
    check(refuses(lambda: gen.checked([("X", 2_000_000, 3_000_000)]), "pseudoautosomal"), "a straddling X block is refused")
    check(refuses(lambda: gen.checked([("Y", 2_000_000, 3_000_000)]), "pseudoautosomal"), "a Y block inside a PAR is refused")
    check(gen.checked(blocks) == blocks, "the generator's own blocks pass the check")
    check(hashlib.sha256(GENERATOR.read_bytes()).hexdigest() == GENERATOR_SHA256,
          "the committed generator output is the pinned one")
    if MAP.exists():
        fresh = gen.generate(MAP)
        check(hashlib.sha256(fresh.encode()).hexdigest() == GENERATOR_SHA256 and fresh == GENERATOR.read_text(),
              "the generator reproduces the committed output from the genetic map")
    else:
        print(f"skipped: {MAP} is not on this host")

    # The tracked regions files the published panels name hold no X, Y or MT row: those are in the generator's own file,
    # and the new panels' runbook merges them into copies (#428).
    for name in ("hgdp1kgp-hg38-ld/ld_regions_hg38.tsv", "hgdp1kgp-hg38-amr-ld/ld_regions_hg38.amr.tsv"):
        with (ROOT / "resources/reference-resources" / name).open() as fh:
            chroms = {r["chr"] for r in csv.DictReader(fh, delimiter="\t")}
        check(chroms == {str(i) for i in range(1, 23)}, f"{name} is the autosomal file as published, with no X, Y or MT row: {sorted(chroms)}")
    # Merging into a copy gives each named ancestry its rows after its autosomes, and touches nothing else.
    blocks = gen.read_blocks(GENERATOR)
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "ld_regions_hg38.tsv"
        shutil.copy(ROOT / "resources/reference-resources/hgdp1kgp-hg38-ld/ld_regions_hg38.tsv", copy)
        gen.merge(copy, blocks, ["AFR", "EAS", "EUR", "SAS"])
        with copy.open() as fh: rows = list(csv.DictReader(fh, delimiter="\t"))
        for ancestry in ("AFR", "EAS", "EUR", "SAS"):
            mine = [(r["chr"], int(r["start"]), int(r["end"])) for r in rows
                    if r["ancestry"] == ancestry and r["chr"] in ("X", "Y", "MT")]
            check(mine == blocks, f"a merged copy: {ancestry} rows")
    # The AMR build appends them (relabelled AMR) in memory, and only when X, Y or MT is asked for.
    with (ROOT / "resources/reference-resources/hgdp1kgp-hg38-amr-ld/ld_regions_hg38.amr.tsv").open() as fh:
        amr_rows = list(csv.DictReader(fh, delimiter="\t"))
    check(gen.extend_regions(amr_rows, GENERATOR, "AMR", ["1", "22"]) is amr_rows, "an autosome-only AMR run gets its rows back as read")
    both = gen.extend_regions(amr_rows, GENERATOR, "AMR", ["22", "X", "MT"])
    extra = both[len(amr_rows):]
    check(len(both) == len(amr_rows) + sum(b[0] in ("X", "MT") for b in blocks) and {r["chr"] for r in extra} == {"X", "MT"}
          and all(r["ancestry"] == "AMR" and r["boundary_layout"] == "EUR" for r in extra),
          "X and MT asked for: their blocks are appended, relabelled AMR, and Y's are not")


def test_amr_opt_in() -> None:
    """The AMR CLI requires a safe --out and defaults to autosomal regions and cohort."""
    amr = load("build_amr_panel")
    argv = sys.argv
    try:
        sys.argv = ["build_amr_panel.py"]
        check(usage_error(amr.main, "--out"), "no --out is a usage error: there is no default directory to rewrite")
        sys.argv = ["build_amr_panel.py", "--out", str(amr.PUBLISHED)]
        check(refuses(amr.main, "OGL-00017", str(amr.PUBLISHED)), "the published OGL-00017 directory is refused, by name")
        with tempfile.TemporaryDirectory() as tmp:
            alias = Path(tmp) / "published"
            alias.symlink_to(amr.PUBLISHED)
            sys.argv = ["build_amr_panel.py", "--out", str(alias / "new")]
            check(refuses(amr.main, "OGL-00017", str(alias / "new")),
                  "an output inside the published panel is also refused through a symlink")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / acquire.META).touch()
            cohort = source / "cohort_populations.tsv"
            cohort.touch()
            regions = root / "regions.tsv"
            rows = "chr\tstart\tend\tancestry\n1\t1\t10\tAMR\n22\t1\t10\tAMR\n"
            regions.write_text(rows)
            out = root / "panel"

            class MembershipStarted(Exception):
                pass

            def start_membership(_steps, name, command):
                check(name == "membership" and command[command.index("--cohort") + 1] == str(cohort),
                      "without --chromosomes the AMR CLI uses the original cohort table")
                raise MembershipStarted

            run_step = amr.Steps.run
            revision = amr.revision
            sys.argv = ["build_amr_panel.py", "--out", str(out), "--reference-root", str(root),
                        "--regions", str(regions), "--non-autosomal", str(root / "absent.tsv"),
                        "--cpus", str(len(os.sched_getaffinity(0))), "--readers", "1",
                        "--plink-threads", "1", "--jobs", "1"]
            try:
                amr.Steps.run = start_membership
                amr.revision = lambda: {"commit": "fixture"}
                try:
                    amr.main()
                except MembershipStarted:
                    pass
                else:
                    raise AssertionError("AMR CLI did not start membership")
            finally:
                amr.Steps.run = run_step
                amr.revision = revision
            run, = (out / "runs").iterdir()
            check((run / "regions.tsv").read_text() == rows and not (run / "regions.declared.tsv").exists(),
                  "the default AMR build keeps the autosomal regions and original fileset")
    finally:
        sys.argv = argv


def test_conversion_record_reader() -> None:
    """One reader of the conversion record, the registry's: a malformed one is refused by name, not a KeyError."""
    from ld_registry.conversion import ConversionRefusal
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp); keep = tmp / "AFR.keep"; keep.write_text("#IID\nA\n")
        source = tmp / "chrY"; record = tmp / "chrY.conversion.json"
        sha = hashlib.sha256(keep.read_bytes()).hexdigest()
        for text in ("not json", "[]", "{}", json.dumps({"provenance": {}}), json.dumps({"provenance": {}, "inputs": {}}),
                     json.dumps({"provenance": {"mac_min": 10}, "inputs": "x"}),
                     json.dumps({"provenance": {}, "inputs": {"keep": sha}})):
            record.write_text(text)
            check(refuses(lambda: run_panels.conversion_of(source, keep), "chrY.conversion.json"),
                  f"a malformed record {text!r} is refused naming the record")
        record.write_text(json.dumps({"inputs": {"keep": sha}, "provenance": {"mac_min": 10}}))
        check(run_panels.conversion_of(source, keep) == {"mac_min": 10}, "a record converted from the keep is read")
        # The reader is the registry's: it hashes the keep once however it is asked.
        from ld_registry import conversion as registry
        check(registry.provenance_converted_from(record, keep, sha) == {"mac_min": 10}, "the registry reads it, given the keep's hash")
        try: registry.provenance_converted_from(record, keep, "0" * 64)
        except ConversionRefusal as exc: check("another keep" in str(exc), "and refuses another keep")
        else: raise AssertionError("another keep was accepted")


def test_one_chromosome_list() -> None:
    """The tools take their chromosome lists from the registry's record module, not their own."""
    from ld_registry import record
    check(materialize.CHROMOSOMES == list(record.CHROMOSOMES) and materialize.HAPLOID == record.CONVERTED_CHROMOSOMES,
          "materialisation's lists are the registry's")
    check(acquire.DEFAULT_CHROMOSOMES == list(record.AUTOSOMES) and sys.modules["build_amr_panel"].DEFAULT_CHROMOSOMES == list(record.AUTOSOMES),
          "the default lists are the registry's autosomes")
    from ld_registry import recipe
    check(not hasattr(recipe, "MAC_MIN_HAPLOID"), "the recipe restates no engine floor")


# --------------------------------------------------------------------------- 7. run_panels


def test_run_panels_floors() -> None:
    args = SimpleNamespace(mac=50, maf=None, max_missing=None, cumvar=.99, min_k=250)
    conv = {"mac_min": 10}
    check(run_panels.variant_floor("1", args) == (50, None, None)
          and run_panels.variant_floor("22", args) == (50, None, None)
          and run_panels.variant_floor("X", args) == (50, None, None),
          "autosomes and X keep MAC 50")
    check(run_panels.variant_floor("Y", args, conv) == (10, None, 0.0) and run_panels.variant_floor("MT", args, conv) == (10, None, 0.0),
          "Y and MT take the conversion's MAC floor and complete variants only")
    maf = SimpleNamespace(mac=50, maf=.01, max_missing=.2, cumvar=.99, min_k=250)
    check(run_panels.variant_floor("Y", maf, conv) == (10, None, 0.0) and run_panels.variant_floor("MT", maf, conv) == (10, None, 0.0),
          "--maf does not bypass Y and MT: the conversion's MAC and complete variants whatever it says")
    check(run_panels.variant_floor("X", maf) == (None, .01, .2) and run_panels.variant_floor("7", maf) == (None, .01, .2),
          "a MAF floor replaces the MAC floor on the autosomes and X, as before")
    check(not hasattr(run_panels, "HAPLOID_MAC") and not any("haploid" in a for a in run_panels_options()),
          "nothing restates or overrides the engine's MAC floor on Y and MT")
    row = {"chr": "Y", "start": "2781480", "end": "56887902", "ancestry": "AFR"}
    with tempfile.TemporaryDirectory() as tmp:
        g, m = Path(tmp) / "pgen", Path(tmp) / "keep"; (g / "AFR").mkdir(parents=True); m.mkdir()
        (m / "AFR.keep").write_text("#IID\nA\nB\n")
        keep_sha = hashlib.sha256((m / "AFR.keep").read_bytes()).hexdigest()
        for chrom in ("Y", "MT"):
            (g / "AFR" / f"chr{chrom}.conversion.json").write_text(json.dumps(
                {"inputs": {"keep": keep_sha}, "provenance": {"mac_min": 7, "keep_sha256": "e" * 64}}))
        cmd = run_panels.block_command(row, g, m, Path("/r"), args, Path("c.py"))
        check(cmd[cmd.index("--mac") + 1] == "7" and cmd[cmd.index("--keep") + 1] == f"{g}/AFR/chrY.keep"
              and cmd[cmd.index("--max-missing") + 1] == "0.0" and cmd[cmd.index("--pfile") + 1] == f"{g}/AFR/chrY",
              f"Y is built from the conversion's effective keep, at the conversion's floor: {cmd}")
        check(cmd[cmd.index("--conversion") + 1] == f"{g}/AFR/chrY.conversion.json", "and carries the conversion's record")
        mt = run_panels.block_command(dict(row, chr="MT"), g, m, Path("/r"), args, Path("c.py"))
        check(mt[mt.index("--keep") + 1] == f"{g}/AFR/chrMT.keep" and mt[mt.index("--conversion") + 1] == f"{g}/AFR/chrMT.conversion.json",
              "MT is built from its conversion's keep")
        auto = run_panels.block_command(dict(row, chr="1"), g, m, Path("/r"), args, Path("c.py"))
        xcmd = run_panels.block_command(dict(row, chr="X"), g, m, Path("/r"), args, Path("c.py"))
        check("--conversion" not in auto and "--conversion" not in xcmd, "only Y and MT carry a conversion record")
        check(auto[auto.index("--mac") + 1] == "50" and "--max-missing" not in auto
              and auto[auto.index("--keep") + 1] == f"{m}/AFR.keep", "an autosome's command is as before")
        # A fileset converted from another keep (the related members', say) is refused, by sha256.
        (g / "AFR" / "chrY.conversion.json").write_text(json.dumps(
            {"inputs": {"keep": "0" * 64}, "provenance": {"mac_min": 7, "keep_sha256": "e" * 64}}))
        check(refuses(lambda: run_panels.block_command(row, g, m, Path("/r"), args, Path("c.py")), "another keep"),
              "a Y fileset converted from a keep other than the run's is refused")
        (g / "AFR" / "chrY.conversion.json").unlink()
        check(refuses(lambda: run_panels.block_command(row, g, m, Path("/r"), args, Path("c.py")), "chrY.conversion.json"),
              "a Y fileset with no conversion record is refused")


def run_panels_options() -> list[str]:
    """The options run_panels declares, from its --help."""
    done = subprocess.run([sys.executable, str(TOOLS / "run_panels.py"), "--help"], capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": os.pathsep.join([str(TOOLS), os.environ.get("PYTHONPATH", "")])})
    return [w for w in done.stdout.split() if w.startswith("--")]


def main() -> None:
    tests = [test_acquire, test_membership_rewrites_nothing, test_membership_opt_in, test_membership, test_x_conversion, test_materialise_main, test_materialise_opt_in, test_haploid_failure_is_loud, test_haploid_failure_with_stale_record, test_par_boundaries, test_materialise, test_x_copies, test_x_par_is_diploid,
             test_x_straddle_refused, test_cli_refuses_straddling_interval, test_freeze_members, test_gates_take_sexes, test_y_and_mt, test_conversion_provenance, test_take_sexes_and_single_helpers, test_amr_haploid, test_stale_haploid_block_refused, test_alid_labels, test_extracted_sexes, test_lazy_engine_import, test_sorting,
             test_generator, test_amr_opt_in, test_conversion_record_reader, test_one_chromosome_list, test_ref_check, test_run_panels_floors]
    failed = []
    for test in tests:
        try:
            test()
        except Exception as exc:  # report every failing test, not only the first
            failed.append(test.__name__)
            print(f"FAIL {test.__name__}: {type(exc).__name__}: {str(exc)[:300]}")
    import opengwasdb
    print(f"opengwasdb at {opengwasdb.__file__}")
    if failed:
        raise SystemExit(f"{len(failed)} of {len(tests)} tests failed: {', '.join(failed)}")
    print(f"ok — {checks} checks passed")


if __name__ == "__main__":
    main()
