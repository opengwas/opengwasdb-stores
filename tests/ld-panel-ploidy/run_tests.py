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

import csv
import gzip
import hashlib
import importlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools" / "ld-panel"
sys.path.insert(0, str(TOOLS))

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


construct_block = importlib.import_module("construct_block")
acquire = importlib.import_module("acquire_hgdp1kgp")
materialize = importlib.import_module("materialize_reference")
run_panels = importlib.import_module("run_panels")

N = 771
MALES = np.arange(N) % 2 == 0
SEXES = [1 if male else 2 for male in MALES]


def variants(chrom: str, positions: list[int]) -> list[dict[str, object]]:
    """Records REF T, ALT A, whose dosage counts ALT (A is the canonical effect allele)."""
    return [{"chrom": chrom, "pos": p, "allele1": "T", "allele2": "A", "counted": "A"}
            for p in positions]


# --------------------------------------------------------------------------- 1. acquisition


def test_acquire() -> None:
    check(acquire.DEFAULT_CHROMOSOMES == [str(i) for i in range(1, 23)] + ["X", "Y"],
          "acquisition's default chromosomes are 1-22, X and Y")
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
        out = tmp / "cohort_populations.tsv"
        acquire.labels(meta, out)
        table = list(csv.DictReader(out.open(), delimiter="\t"))
        check([(r["sample"], r["sex_karyotype"], r["sex"]) for r in table]
              == [("M1", "XY", "1"), ("F1", "XX", "2"), ("A1", "ambiguous", "0"), ("N1", "", "0")],
              "the cohort table keeps the karyotype and its plink sex code")


# --------------------------------------------------------------------------- 2. membership

MAPPING = ("population\tpanel\tstatus\treason\tsource_regions\n"
           "POP\tAFR\tincluded\tcontinental_panel\tAFR\n")
COHORT_HEAD = "sample\tpopulation\tproject\tgenetic_region\thigh_quality\tsex_karyotype\tsex\n"


def membership(tmp: Path, body: str) -> subprocess.CompletedProcess[str]:
    (tmp / "cohort.tsv").write_text(COHORT_HEAD + body)
    (tmp / "mapping.tsv").write_text(MAPPING)
    return subprocess.run([sys.executable, str(TOOLS / "make_membership.py"), "--cohort", str(tmp / "cohort.tsv"),
                           "--mapping", str(tmp / "mapping.tsv"), "--out", str(tmp / "out")],
                          capture_output=True, text=True)


def test_membership() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        done = membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\nF1\tPOP\tHGDP\tAFR\ttrue\tXX\t2\n"
                               "X9\tPOP\tHGDP\tAFR\tfalse\tambiguous\t0\n")
        check(done.returncode == 0, f"membership failed: {done.stderr}")
        check((tmp / "out/AFR.sex").read_text() == "#IID\tSEX\nM1\t1\nF1\t2\n",
              "the per-ancestry --update-sex file lists the kept samples with 1 male, 2 female")
        check((tmp / "out/AFR.males.keep").read_text() == "#IID\nM1\n",
              "Y is built from a males-only keep file")
        check((tmp / "out/AFR.keep").read_text() == "#IID\nM1\nF1\n", "the keep file is unchanged")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        refused = membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\nA1\tPOP\tHGDP\tAFR\ttrue\tambiguous\t0\n")
        check(refused.returncode != 0 and "A1" in refused.stderr and "ambiguous" in refused.stderr,
              f"a kept sample that is neither XX nor XY must be refused by name: {refused.stderr!r}")
        check(not (tmp / "out/AFR.keep").exists(), "a refused membership writes no keep file")


def test_mt_keep() -> None:
    """A sample with no chrM call is absent from the MT keep and present in the autosomal keep."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "uncovered.json").write_text(json.dumps({"samples_without_any_call": ["F1"]}))
        (tmp / "cohort.tsv").write_text(COHORT_HEAD + "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\nF1\tPOP\tHGDP\tAFR\ttrue\tXX\t2\n"
                                        "F2\tPOP\tHGDP\tAFR\ttrue\tXX\t2\n")
        (tmp / "mapping.tsv").write_text(MAPPING)
        done = subprocess.run([sys.executable, str(TOOLS / "make_membership.py"), "--cohort", str(tmp / "cohort.tsv"),
                               "--mapping", str(tmp / "mapping.tsv"), "--out", str(tmp / "out"),
                               "--mt-uncovered", str(tmp / "uncovered.json")], capture_output=True, text=True)
        check(done.returncode == 0, f"membership failed: {done.stderr}")
        check((tmp / "out/AFR.keep").read_text() == "#IID\nM1\nF1\nF2\n", "the autosomal keep holds the uncovered sample")
        check((tmp / "out/AFR.mt.keep").read_text() == "#IID\nM1\nF2\n", "the MT keep lacks the sample with no chrM call")
        record = json.loads((tmp / "out/membership.mt.json").read_text())
        check(record["MT"]["AFR"] == 2 and record["without_any_call"]["AFR"] == 1, "the MT keep's count is recorded")
        check(json.loads((tmp / "out/membership.json").read_text()) == {"AFR": 3, "EAS": 0, "EUR": 0, "SAS": 0}, "membership.json is as before")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp); membership(tmp, "M1\tPOP\tHGDP\tAFR\ttrue\tXY\t1\n")
        check(not (tmp / "out/AFR.mt.keep").exists(), "no MT keep without the uncovered-sample input")


# --------------------------------------------------------------------------- 3. materialisation


def test_materialise() -> None:
    plink, vcf, keep, sex = Path("plink2"), Path("x.vcf.bgz"), Path("A.keep"), Path("A.sex")
    for chrom in ("X", "Y"):
        cmd = materialize.conversion_command(plink, vcf, keep, Path("out"), 50, sex=sex)
        check("--update-sex" in cmd and cmd[cmd.index("--update-sex") + 1] == str(sex),
              f"chr{chrom}'s conversion carries --update-sex")
        check("--split-par" not in cmd, "PAR stays on chrX: no --split-par")
    plain = materialize.conversion_command(plink, vcf, keep, Path("out"), 50)
    check("--update-sex" not in plain and "--split-par" not in plain, "an autosome's command is unchanged")
    check(materialize.CHROMOSOMES == [str(i) for i in range(1, 23)] + ["X", "Y"],
          "materialisation loops over 1-22, X and Y")
    check(materialize.chromosome_mac("1", 50) == 50 and materialize.chromosome_mac("X", 50) == 50
          and materialize.chromosome_mac("Y", 50) == 10 and materialize.chromosome_mac("MT", 50) == 10,
          "the conversion floor is MAC 10 on Y and MT, the given floor elsewhere")
    check("--geno" in materialize.conversion_command(plink, vcf, keep, Path("o"), 10, sex=sex, complete_only=True),
          "Y and MT keep complete variants only")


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
    check(refuses(lambda: construct_block.construct_block(bad, v, sexes=SEXES, mac_threshold=10), "male"),
          "a heterozygous male call outside the PARs is refused")
    unknown = list(SEXES); unknown[3] = 0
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


def test_y_and_mt() -> None:
    males = 100
    g = np.zeros((males, 3))
    g[:30, 0] = 2; g[:5, 1] = 2; g[:60, 2] = 2
    result = construct_block.construct_block(g, variants("Y", [3_000_000, 3_000_100, 3_000_200]),
                                             sexes=[1] * males, mac_threshold=10, component_floor=1)
    check([(r["BP"], r["EAF"], r["MAC"]) for r in result.variant_table]
          == [(3_000_000, 0.3, 30.0), (3_000_200, 0.6, 40.0)],
          f"Y counts one copy per male: {[(r['BP'], r['EAF'], r['MAC']) for r in result.variant_table]}")
    check(result.provenance["mac_threshold"] == 10 and result.provenance["ploidy"]["zone"] == "Y_MALE",
          "the Y block records its floor and zone")
    check(refuses(lambda: construct_block.construct_block(
        g, variants("Y", [3_000_000, 3_000_100, 3_000_200]), sexes=[1] * 99 + [2], mac_threshold=10), "male"),
        "a female among Y's samples is refused")
    check(refuses(lambda: construct_block.construct_block(
        g, variants("Y", [3_000_000, 3_000_100, 3_000_200]), mac_threshold=10), "sex"),
        "Y without sexes is refused")
    check(refuses(lambda: construct_block.construct_block(
        g, variants("Y", [3_000_000, 3_000_100, 10_001 + 100]), sexes=[1] * males, mac_threshold=10), "pseudoautosomal"),
        "a Y record inside a PAR is refused")

    n = 200
    mt = np.zeros((n, 2)); mt[:40, 0] = 2; mt[:100, 1] = 2
    out = construct_block.construct_block(mt, variants("chrM", [100, 200]), mac_threshold=10, component_floor=1)
    check([(r["CHR"], r["SNP"], r["EAF"], r["MAC"]) for r in out.variant_table]
          == [("MT", "MT:100:A:T", 0.2, 40.0), ("MT", "MT:200:A:T", 0.5, 100.0)],
          f"chrM becomes MT and MT is haploid in everyone: {out.variant_table}")
    het = mt.copy(); het[0, 0] = 1
    check(refuses(lambda: construct_block.construct_block(het, variants("MT", [100, 200]), mac_threshold=10), "haploid"),
          "a heterozygous MT call is refused")


def test_alid_labels() -> None:
    check(construct_block.canonical_alid("chrM", 100, "T", "A") == "MT:100:A:T", "chrM:… becomes MT:…")
    check(construct_block.canonical_alid("chrX", 5, "G", "C") == "X:5:C:G", "chrX is X")
    check(construct_block.canonical_alid("chr1", 5, "G", "C") == "1:5:C:G", "autosomes are as before")


def test_psam_sexes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        psam = Path(tmp) / "b.psam"
        psam.write_text("#IID\tSEX\nB\t2\nA\t1\nC\t0\n")
        check(construct_block.psam_sexes(psam, ["A", "B", "C"]) == [1, 2, 0], "the psam's SEX column, in id order")
        psam.write_text("#FID\tIID\tSEX\n0\tA\t1\n")
        check(construct_block.psam_sexes(psam, ["A"]) == [1], "a psam with an FID column reads too")
        psam.write_text("#IID\nA\n")
        check(construct_block.psam_sexes(psam, ["A"]) == [0], "no SEX column means unknown")


# --------------------------------------------------------------------------- 5. sorting


def test_sorting() -> None:
    amr = importlib.import_module("build_amr_panel")
    check(amr.ordered_chromosomes([{"chr": c} for c in ("X", "10", "2", "MT", "Y", "1")])
          == ["1", "2", "10", "X", "Y", "MT"], "chromosomes sort 1-22, X, Y, MT")
    check(amr.DEFAULT_CHROMOSOMES == [str(i) for i in range(1, 23)] + ["X"], "the AMR defaults include X")
    pin = importlib.import_module("pin_production_regions")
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
    comparison = importlib.import_module("compare_eur_imputation")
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
GENERATOR_SHA256 = "1ad80ecf5b190da121a77c77f0efe4391453b690233344b9f938c14773a702db"
MAP = Path("/data/opengwasdb/reference/genetic-map/eagle-hapmap2-hg38/original/genetic_map_hg38_withX.txt.gz")


def test_generator() -> None:
    from opengwasdb.variants.ploidy import span_zone
    gen = importlib.import_module("make_non_autosomal_regions")
    # A synthetic map: 1 cM/Mb everywhere, with a recombination peak every 1.5 Mb.
    positions = np.arange(233_451, 156_005_413, 10_000)
    rate = np.where(positions % 1_500_000 < 20_000, 40.0, 1.0)
    cm = np.concatenate([[0.0], np.cumsum(rate[:-1] * np.diff(positions) / 1e6)])
    blocks = gen.non_autosomal_blocks(positions, cm)
    x = [b for b in blocks if b[0] == "X"]
    check(blocks[0] == ("X", 10_001, 2_781_479) and blocks[-1][0] == "MT"
          and ("X", 155_701_383, 156_030_895) in blocks and ("Y", 2_781_480, 56_887_902) in blocks
          and ("MT", 1, 16_569) in blocks, "PAR1, PAR2, Y and MT are one block each")
    check(sum(1 for b in blocks if b[0] == "Y") == 1 and sum(1 for b in blocks if b[0] == "MT") == 1
          and sum(1 for b in x if b[1] == 10_001) == 1 and sum(1 for b in x if b[2] == 156_030_895) == 1,
          "no chromosome or PAR is split")
    for chrom, start, end in x:
        span_zone(chrom, start, end)        # raises when a block crosses a PAR boundary
    non_par = [b for b in x if b[1] > 2_781_479 and b[2] < 155_701_383]
    check(non_par[0][1] == 2_781_480 and non_par[-1][2] == 155_701_382, "non-PAR blocks tile X outside the PARs")
    check(all(a[2] == b[1] for a, b in zip(non_par, non_par[1:])), "adjacent blocks share their boundary position")
    check(any(b[2] == gen.CENTROMERE_CUT for b in non_par), "the centromere is a boundary")
    check(all(b[1] < b[2] for b in blocks), "every block has positive length")
    check(75 <= len(non_par) <= 95, f"about 85 non-PAR blocks on a map of this length, got {len(non_par)}")

    check(hashlib.sha256(GENERATOR.read_bytes()).hexdigest() == GENERATOR_SHA256,
          "the committed generator output is the pinned one")
    if MAP.exists():
        fresh = gen.generate(MAP)
        check(hashlib.sha256(fresh.encode()).hexdigest() == GENERATOR_SHA256 and fresh == GENERATOR.read_text(),
              "the generator reproduces the committed output from the genetic map")
    else:
        print(f"skipped: {MAP} is not on this host")

    # The regions files hold the committed autosomal rows and these rows for every ancestry.
    for name, ancestries in (("hgdp1kgp-hg38-ld/ld_regions_hg38.tsv", ["AFR", "EAS", "EUR", "SAS"]),
                             ("hgdp1kgp-hg38-amr-ld/ld_regions_hg38.amr.tsv", ["AMR"])):
        with (ROOT / "resources/reference-resources" / name).open() as fh:
            rows = list(csv.DictReader(fh, delimiter="\t"))
        for ancestry in ancestries:
            mine = [(r["chr"], int(r["start"]), int(r["end"])) for r in rows
                    if r["ancestry"] == ancestry and r["chr"] in ("X", "Y", "MT")]
            check(mine == [(c, s, e) for c, s, e in gen.read_blocks(GENERATOR)], f"{name}: {ancestry} rows")


# --------------------------------------------------------------------------- 7. run_panels


def test_run_panels_floors() -> None:
    args = SimpleNamespace(mac=50, maf=None, max_missing=None, haploid_mac=10, cumvar=.99, min_k=250)
    check(run_panels.variant_floor("1", args) == (50, None, None)
          and run_panels.variant_floor("22", args) == (50, None, None)
          and run_panels.variant_floor("X", args) == (50, None, None),
          "autosomes and X keep MAC 50")
    check(run_panels.variant_floor("Y", args) == (10, None, 0.0)
          and run_panels.variant_floor("MT", args) == (10, None, 0.0),
          "Y and MT take MAC 10 and complete variants only")
    maf = SimpleNamespace(mac=50, maf=.01, max_missing=.2, haploid_mac=10, cumvar=.99, min_k=250)
    check(run_panels.variant_floor("Y", maf) == (None, .01, .2), "a MAF floor replaces the MAC floor on Y too")
    check(run_panels.keep_name("Y", "AFR") == "AFR.males.keep" and run_panels.keep_name("X", "AFR") == "AFR.keep"
          and run_panels.keep_name("MT", "AFR") == "AFR.mt.keep", "Y is built from the males' keep, MT from the MT keep")
    row = {"chr": "Y", "start": "2781480", "end": "56887902", "ancestry": "AFR"}
    with tempfile.TemporaryDirectory() as tmp:
        g = Path(tmp); (g / "AFR").mkdir()
        cmd = run_panels.block_command(row, g, Path("/m"), Path("/r"), args, Path("c.py"))
        check(cmd[cmd.index("--mac") + 1] == "10" and cmd[cmd.index("--keep") + 1] == "/m/AFR.males.keep"
              and cmd[cmd.index("--max-missing") + 1] == "0.0" and cmd[cmd.index("--pfile") + 1] == f"{g}/AFR/chrY",
              f"Y's command carries the haploid floor and the males' keep: {cmd}")
        mt = run_panels.block_command(dict(row, chr="MT"), g, Path("/m"), Path("/r"), args, Path("c.py"))
        check(mt[mt.index("--mac") + 1] == "10" and mt[mt.index("--keep") + 1] == "/m/AFR.mt.keep",
              "MT's command carries the haploid floor and the MT keep")
        auto = run_panels.block_command(dict(row, chr="1"), g, Path("/m"), Path("/r"), args, Path("c.py"))
    check(auto[auto.index("--mac") + 1] == "50" and "--max-missing" not in auto
          and auto[auto.index("--keep") + 1] == "/m/AFR.keep", "an autosome's command is as before")


def main() -> None:
    tests = [test_acquire, test_membership, test_mt_keep, test_materialise, test_x_copies, test_x_par_is_diploid,
             test_x_straddle_refused, test_y_and_mt, test_alid_labels, test_psam_sexes, test_sorting,
             test_generator, test_run_panels_floors]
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
