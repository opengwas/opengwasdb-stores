#!/usr/bin/env python3
"""One tiny real build through the recipe, then a rebuild from its record (#541).

A synthetic two-chromosome panel (60 samples, 120 variants a chromosome,
written with pgenlib, the engine's own reader's library) is built as a
Genotype Store by `ld_registry.recipe` and the real `opengwasdb ld build` and
`validate`, and its record written with the build's `rebuild`. That record is
then rebuilt into a new directory, and the two Stores' `opengwasdb ld info`
must differ only in the build's own fields. No host data is read; each engine
command costs about two seconds, nearly all of it the CLI starting. The one
thing not run for real is the published LD Store whose `source.sha256` the
staged copies are checked against: no LD Store of this panel exists, so the
test answers that one `opengwasdb ld info` with checksums it computed itself.

Run from the repository root:
    python3 tests/ld-registry/test_tiny_build.py
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np
import yaml

from ld_registry import compare, rebuild, recipe, record
from yardstick.fixture import write_byte_genome_for, write_pgen_chromosomes

PANEL = "T"
CHROMS = (21, 22)
N_SAMPLES = 60
N_VARIANTS = 120


def write_panel(root: Path) -> recipe.Inputs:
    """A panel in the recipe's layout: `pgen/T/chr{21,22}.*`, `keep/T.keep` and `pcs/T.eigenvec`."""
    rng = np.random.default_rng(541)
    ids = [f"S{i:03d}" for i in range(N_SAMPLES)]
    (root / "keep").mkdir(parents=True)
    (root / "keep" / f"{PANEL}.keep").write_text("#IID\n" + "".join(f"{s}\n" for s in ids))
    pcs = rng.normal(size=(N_SAMPLES, 12))
    (root / "pcs").mkdir()
    (root / "pcs" / f"{PANEL}.eigenvec").write_text(
        "#IID\t" + "\t".join(f"PC{i + 1}" for i in range(12)) + "\n"
        + "".join(s + "\t" + "\t".join(f"{v:.6f}" for v in row) + "\n" for s, row in zip(ids, pcs))
    )
    pgens = write_pgen_chromosomes(root / "pgen" / PANEL, CHROMS, ids, N_VARIANTS, rng)
    genome = write_byte_genome_for(pgens, root / "genome" / "T.bytes")
    return recipe.Inputs(
        root / "pgen", root / "keep", root / "pcs", chroms=CHROMS, ld_stores_root=root / "stores", byte_genome=genome
    )


def answering_the_ld_store(inputs: recipe.Inputs):
    """`opengwasdb ld info` for real, except of the panel's LD Store, which holds the inputs' sha256."""
    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    files = [inputs.pgen_root / PANEL / f"chr{c}.{e}" for c in CHROMS for e in ("pgen", "psam", "pvar")]
    files += [inputs.keep_root / f"{PANEL}.keep"]
    # OGL-00003's shape: the PC File's digest is `adjustment.pc_file.sha256`, not in `source.sha256`.
    payload = {
        "source": {"kind": "genotypes", "sha256": {path.name: digest(path) for path in files}},
        "adjustment": {"pc_file": {"sha256": digest(inputs.pcs_root / f"{PANEL}.eigenvec"), "source": "tests"}},
    }
    ld_store = str(inputs.ld_stores_root / recipe.store_name(PANEL))

    def run(argv):
        if argv[-1] == ld_store:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.run(list(argv), capture_output=True, text=True, check=False)

    return run


@unittest.skipUnless(shutil.which("opengwasdb"), "the engine's command line is not installed")
class TestATinyRealBuild(unittest.TestCase):
    def test_the_recipe_builds_and_a_rebuild_from_its_record_is_the_same_store(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            ld_root = tmp / "stores" / "ld"
            inputs = write_panel(tmp / "in")
            plan = recipe.plan_build("genotype_store", PANEL, tmp / "built", inputs, threads=2)
            written = recipe.build_store(
                plan, ld_root, "OGL-00099", version="test", environment="dev", info_runner=answering_the_ld_store(inputs)
            )

            document = yaml.safe_load(written.path.read_text(encoding="utf-8"))
            self.assertEqual(document["kind"], "genotype_store")
            self.assertEqual(document["provenance"]["n"], N_SAMPLES)
            self.assertEqual(document["rebuild"]["script"], "opengwasdb ld build --genotypes")
            missing = {error.field for error in record.load_record(written.path)[1]}
            self.assertEqual(missing, {"label", "status", "licence", "used_for"})

            before = written.path.read_bytes()
            again = rebuild.rebuild_store(ld_root, "OGL-00099", tmp / "rebuilt")
            found, problems = compare.accept(
                again.original, again.store, recorded_sha256=again.recorded_sha256, keep=again.keep,
            )
            self.assertEqual(again.original, plan.store)
            self.assertEqual(again.commands[-1][2], "validate", "the recorded validate ran, once")
            self.assertEqual(again.keep, tmp / "rebuilt" / "inputs" / f"{PANEL}.keep")
            self.assertEqual(problems, [])
            self.assertEqual(compare.failures(found), [], compare.render(found))
            self.assertIn("build.created_at", [d.field for d in found])
            self.assertEqual(written.path.read_bytes(), before, "a rebuild never writes the record")


def engine_has_pc_check_from() -> bool:
    """The real Y test's skip guard alone: whether plink2 and an `opengwasdb` with `ld build --pc-check-from` are on
    PATH. The lock's engine (v0.30.0) has it, so the test runs wherever the environment is installed."""
    if not (shutil.which("opengwasdb") and shutil.which("plink2")):
        return False
    done = subprocess.run(["opengwasdb", "ld", "build", "--help"], capture_output=True, text=True, check=False)
    return "--pc-check-from" in done.stdout


def write_x_and_y(root: Path, ids: list[str], rng: np.random.Generator) -> None:
    """chrX (males homozygous, as the conversion leaves them; sex in the psam) and chrY, by the engine's own
    `ld convert` from a tiny unphased VCF, which writes its effective keep and conversion record."""
    import pgenlib

    males = set(ids[: 2 * N_SAMPLES // 3])  # 40 males: n - k - 1 must exceed 20.84 (ld-store §12)
    pgen = root / "pgen" / PANEL
    (root / "keep" / "sex.tsv").write_text("#IID\tSEX\n" + "".join(f"{s}\t{1 if s in males else 2}\n" for s in ids))
    (pgen / "chrX.psam").write_text("#IID\tSEX\n" + "".join(f"{s}\t{1 if s in males else 2}\n" for s in ids))
    positions = np.sort(rng.choice(np.arange(10_000_000, 12_000_000), N_VARIANTS, replace=False))
    lines = ["#CHROM\tPOS\tID\tREF\tALT\tFILTER"] + [
        f"X\t{p}\tX:{p}:{'ACGT'[p % 4]}:{'ACGT'[(p + 1) % 4]}\t{'ACGT'[p % 4]}\t{'ACGT'[(p + 1) % 4]}\tPASS" for p in positions
    ]
    (pgen / "chrX.pvar").write_text("\n".join(lines) + "\n")
    writer = pgenlib.PgenWriter(str(pgen / "chrX.pgen").encode(), N_SAMPLES, N_VARIANTS, False, hardcall_phase_present=True)
    for _ in range(N_VARIANTS):
        alleles = rng.integers(0, 2, size=N_SAMPLES, dtype=np.int32)
        pairs = np.stack([alleles, alleles], axis=1)
        for index, sample in enumerate(ids):
            if sample not in males:
                pairs[index, 1] = rng.integers(0, 2)
        writer.append_alleles(pairs.reshape(-1).astype(np.int32), all_phased=True)
    writer.close()
    # X's drop record, which `ld convert` writes beside a converted X (opengwasdb#526) and the build refuses
    # an X fileset without: this X was written by hand, no male heterozygous, so no site is dropped.
    from opengwasdb.ld.build.conversion import X_MALE_HET_RULE
    from opengwasdb.ld.build.inputs import Samples

    (pgen / "chrX.x-male-het.json").write_text(json.dumps({
        "chromosome": "X", "rule": X_MALE_HET_RULE, "dropped": 0, "sites": [],
        "samples_sha256": Samples(tuple(ids)).sha256(),
    }, indent=1) + "\n")
    vcf = ["##fileformat=VCFv4.2", '##FILTER=<ID=PASS,Description="p">', "##contig=<ID=chrY,length=57227415>",
           '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">',
           "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + "\t".join(ids)]
    for k in range(80):
        gts = [("1" if rng.random() < 0.4 else "0") if s in males else "." for s in ids]
        vcf.append(f"chrY\t{8_000_000 + k * 5000}\t.\t{'ACGT'[k % 4]}\t{'ACGT'[(k + 1) % 4]}\t.\tPASS\t.\tGT\t" + "\t".join(gts))
    (root / "chrY.vcf").write_text("\n".join(vcf) + "\n")
    subprocess.run(
        ["opengwasdb", "ld", "convert", "Y", "--source", str(root / "chrY.vcf"), "--keep", str(root / "keep" / f"{PANEL}.keep"),
         "--out", str(pgen / "chrY"), "--panel", PANEL, "--sex", str(root / "keep" / "sex.tsv")],
        check=True, capture_output=True, text=True,
    )


@unittest.skipUnless(engine_has_pc_check_from(), "needs plink2 and an engine with `ld build --pc-check-from` (opengwasdb#529)")
class TestATinyRealYBuildBorrowingItsMainsCheck(unittest.TestCase):
    """The main Store (chromosomes 21, 22 and X), then a Y Store borrowing its PC Check, through the recipe's real argv."""

    def test_the_y_store_builds_validates_and_names_its_lender(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            ld_root = tmp / "stores" / "ld"
            inputs = write_panel(tmp / "in")
            ids = [f"S{i:03d}" for i in range(N_SAMPLES)]
            write_x_and_y(tmp / "in", ids, np.random.default_rng(519))
            # the main Store holds chrX and the Y Store chrY: a genome of every chromosome's records (opengwasdb#525)
            inputs = dataclasses.replace(inputs, byte_genome=write_byte_genome_for(
                sorted((tmp / "in" / "pgen" / PANEL).glob("chr*.pgen")), tmp / "in" / "genome" / "all.bytes"))
            main, y, _ = recipe.plan_panel(PANEL, tmp / "built", inputs, threads=2)
            self.assertEqual(main.chromosomes, ("21", "22", "X"))
            # no published LD Store of this panel exists: answer its `source.sha256` as test_the_recipe_builds does
            real_info = answering_the_ld_store(inputs)

            def info_runner(argv):
                if argv[-1] == str(main.checksums_from):
                    done = real_info(argv)
                    payload = json.loads(done.stdout)
                    payload["source"]["sha256"].update(
                        {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                         for p in (inputs.pgen_root / PANEL).glob("chrX.*")})
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
                return real_info(argv)

            recipe.build_store(main, ld_root, "OGL-00098", version="test", environment="dev", info_runner=info_runner)
            written = recipe.build_store(y, ld_root, "OGL-00099", version="test", environment="dev", info_runner=info_runner)

            document = yaml.safe_load(written.path.read_text(encoding="utf-8"))
            self.assertEqual(document["chromosomes"], ["Y"])
            lender = document["provenance"]["pc_check_from"]
            self.assertEqual(lender["panel_id"], "hgdp1kgp-v2-T-main")
            self.assertEqual(lender["kind"], "genotype_store")
            self.assertEqual(document["provenance"]["k"], 10)
            self.assertEqual(
                {e.field for e in record.load_record(written.path)[1]}, {"label", "status", "licence", "used_for"})
            self.assertTrue(any(c[2] == "validate" for c in y.commands), "ld validate ran, and passed, or the build raised")


if __name__ == "__main__":
    unittest.main()
