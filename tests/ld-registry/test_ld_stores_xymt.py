#!/usr/bin/env python3
"""The HGDP+1kGP recipe builds X, Y and MT (opengwas/opengwasdb#519; ADR 0109 decisions 5, 13, 14, 15).

A panel's recipe is three Genotype Stores, one sample axis each: the main Store (1-22 and X, the
unrelated keep, X needing every kept sample's sex), the Y Store (Y alone, its effective keep) and
the MT Store (MT alone, its effective keep). Every test runs a fake engine; none builds.

Run from the repository root:
    python3 tests/ld-registry/test_ld_stores_xymt.py
"""

from __future__ import annotations

import hashlib
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

from ld_registry import recipe, record

from test_ld_stores import HOST

PGEN = HOST.pgen_root / "EUR"
OUT = Path("/o")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class TestThreeStoresAPanel(unittest.TestCase):
    """Seam 1."""

    def setUp(self) -> None:
        self.main, self.y, self.mt = recipe.plan_panel("EUR", OUT, HOST)

    def test_the_explicit_byte_genome_is_rendered_in_every_build_and_record(self) -> None:
        genome = Path("/references/GRCh38 reference.bytes")
        inputs = recipe.Inputs(Path("/pgen"), Path("/keeps"), Path("/pcs"), byte_genome=genome)
        plans = recipe.plan_panel("EUR", Path("/out"), inputs)
        for plan in plans:
            with self.subTest(chromosomes=plan.chromosomes):
                self.assertEqual(recipe.argv_values(plan.build, "--byte-genome"), [str(genome)])
                section = recipe.rebuild_section(plan.commands, "fixture", "dev", plan.script)
                self.assertEqual(recipe.argv_values(shlex.split(section["commands"][0]), "--byte-genome"), [str(genome)])
                self.assertNotIn("--byte-genome", plan.validate)

    def test_each_store_holds_its_chromosomes(self) -> None:
        self.assertEqual(self.main.chromosomes, (*map(str, range(1, 23)), "X"))
        self.assertEqual(self.y.chromosomes, ("Y",))
        self.assertEqual(self.mt.chromosomes, ("MT",))
        self.assertEqual({p.kind for p in (self.main, self.y, self.mt)}, {"genotype_store"})

    def test_the_main_store_reads_the_unrelated_keep_and_every_chromosome_but_y_and_mt(self) -> None:
        staged = OUT / "main" / "pgen"
        self.assertEqual(
            recipe.argv_values(self.main.build, "--pgen"),
            [str(staged / f"chr{c}.pgen") for c in (*range(1, 23), "X")],
        )
        self.assertEqual(recipe.argv_values(self.main.build, "--keep"), [str(OUT / "main" / "inputs" / "EUR.keep")])
        self.assertIn((HOST.keep_root / "EUR.keep", OUT / "main" / "inputs" / "EUR.keep"), self.main.copies)
        self.assertEqual(self.main.sex_psam, OUT / "main" / "pgen" / "chrX.psam")

    def test_y_and_mt_read_their_effective_keep(self) -> None:
        for plan, chrom in ((self.y, "Y"), (self.mt, "MT")):
            with self.subTest(chrom=chrom):
                base = OUT / chrom
                self.assertEqual(recipe.argv_values(plan.build, "--pgen"), [str(base / "pgen" / f"chr{chrom}.pgen")])
                self.assertEqual(recipe.argv_values(plan.build, "--keep"), [str(base / "inputs" / f"chr{chrom}.keep")])
                self.assertIn((PGEN / f"chr{chrom}.keep", base / "inputs" / f"chr{chrom}.keep"), plan.copies)
                # the engine reads the conversion record beside the staged pgen
                self.assertIn(
                    (PGEN / f"chr{chrom}.conversion.json", base / "pgen" / f"chr{chrom}.conversion.json"), plan.copies
                )
                self.assertIsNone(plan.sex_psam)

    def test_every_store_shares_r_scale_and_the_flags(self) -> None:
        for plan in (self.main, self.y, self.mt):
            self.assertEqual(recipe.argv_values(plan.build, "--r-scale"), ["511"])
            self.assertEqual(recipe.argv_values(plan.build, "--t-partner"), ["0.01"])
            self.assertEqual(recipe.argv_values(plan.build, "--k"), ["10"])
            self.assertEqual(recipe.argv_values(plan.build, "--mac-min"), ["20"])
            self.assertEqual(recipe.argv_values(plan.build, "--ancestry"), ["EUR"])
            self.assertIn("--genotypes", plan.build)
        self.assertEqual(recipe.argv_values(self.main.build, "--mac-min-haploid"), [])
        for plan in (self.y, self.mt):
            # the engine's own default floor (10) applies: the recipe does not restate it
            self.assertNotIn("--mac-min-haploid", plan.build)
        self.assertFalse(hasattr(recipe, "MAC_MIN_HAPLOID"))

    def test_each_has_its_own_name_and_panel_id_and_validates(self) -> None:
        names = {p.store.name for p in (self.main, self.y, self.mt)}
        self.assertEqual(len(names), 3)
        self.assertEqual(self.y.store, OUT / "Y" / "hgdp1kgp-v2-EUR-Y-k10.store")
        self.assertEqual(recipe.argv_values(self.y.build, "--panel-id"), ["hgdp1kgp-v2-EUR-Y"])
        for plan in (self.main, self.y, self.mt):
            self.assertEqual(plan.validate[:3], ("opengwasdb", "ld", "validate"))
            self.assertEqual(plan.validate[-1], str(plan.store))
            self.assertEqual(plan.script, "opengwasdb ld build --genotypes")

    def test_the_shared_pc_file_is_the_panels(self) -> None:
        for plan in (self.main, self.y, self.mt):
            self.assertIn((HOST.pcs_root / "EUR.eigenvec", plan.store.parent / "inputs" / "EUR.eigenvec"), plan.copies)

    def test_autosome_only_planning_is_unchanged(self) -> None:
        plan = recipe.plan_build("genotype_store", "EUR", OUT, HOST)
        self.assertEqual(plan.chromosomes, tuple(map(str, range(1, 23))))
        self.assertEqual(plan.store, OUT / "hgdp1kgp-v2-EUR-k10.store")
        self.assertIsNone(plan.sex_psam)
        self.assertNotIn("--mac-min-haploid", plan.build)


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestAHaploidStoreBorrowsItsMainsCheck(unittest.TestCase):
    """Round 2: Y and MT pass `--pc-check-from <main Store>`, with the PCs and k the main Store used."""

    def setUp(self) -> None:
        self.main, self.y, self.mt = recipe.plan_panel("EUR", OUT, HOST)

    def test_the_haploid_plans_name_their_lender(self) -> None:
        for plan in (self.y, self.mt):
            self.assertEqual(recipe.argv_values(plan.build, "--pc-check-from"), [str(self.main.store)])
            self.assertEqual(plan.lender, self.main.store)
            for flag, value in (("--pcs", str(plan.store.parent / "inputs" / "EUR.eigenvec")), ("--k", "10"), ("--k-min", "5")):
                self.assertEqual(recipe.argv_values(plan.build, flag), [value])

    def test_the_main_store_borrows_nothing(self) -> None:
        self.assertNotIn("--pc-check-from", self.main.build)
        self.assertIsNone(self.main.lender)


def lender_info(**changes):
    """A passed main Store's `ld info`, as far as the planner reads it."""
    info = {
        "panel": {"id": "hgdp1kgp-v2-EUR-main", "ancestry": "EUR"},
        "adjustment": {"k": 10, "pc_file": {"sha256": "a" * 64}, "pc_check": {"scan": []}},
        "filesets": [{"pgen": {"path": "../pgen/chr1.pgen"}}],
    }
    for dotted, value in changes.items():
        node = info
        *path, last = dotted.split(".")
        for part in path:
            node = node[part]
        if value is None:
            node.pop(last, None)
        else:
            node[last] = value
    return info


class TestPlanningRefusesAMissingOrUnfitLender(TempCase):
    def check(self, info, exists: bool = True):
        import subprocess

        plan = recipe.plan_panel("EUR", self.tmp / "out", HOST)[1]
        if exists:
            plan.lender.mkdir(parents=True, exist_ok=True)

        def runner(argv):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(info), stderr="")

        return recipe.require_lender(plan, runner)

    def test_a_passed_main_store_of_the_panel_is_accepted(self) -> None:
        self.check(lender_info())

    def test_a_main_store_not_built_yet_is_refused(self) -> None:
        with self.assertRaisesRegex(recipe.RecipeRefusal, "main Store.*not built"):
            self.check(lender_info(), exists=False)

    def test_a_store_of_another_panel_or_kind_is_refused(self) -> None:
        for change, message in (
            ({"panel.id": "hgdp1kgp-v2-AFR-main"}, "panel"),
            ({"panel.ancestry": "AFR"}, "ancestry"),
            ({"panel.id": "hgdp1kgp-v2-EUR-Y"}, "panel"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(recipe.RecipeRefusal, message):
                self.check(lender_info(**change))

    def test_a_store_that_ran_no_check_or_borrowed_one_is_refused(self) -> None:
        with self.assertRaisesRegex(recipe.RecipeRefusal, "ran no PC Check"):
            self.check(lender_info(**{"adjustment.pc_check": None}))
        with self.assertRaisesRegex(recipe.RecipeRefusal, "borrowed"):
            self.check(lender_info(**{"adjustment.pc_check_from": {"panel_id": "x"}}))


class TestAHaploidInputsKeepMatchesItsConversion(TempCase):
    """Seam 2."""

    def inputs(self, recorded: str | None = None, keep_text: str = "#IID\nHG1\n") -> recipe.Plan:
        base = self.tmp / "in" / "pgen" / "EUR"
        base.mkdir(parents=True)
        (base / "chrY.keep").write_text(keep_text)
        (base / "chrY.conversion.json").write_text(
            json.dumps({"chromosome": "Y", "provenance": {"keep_sha256": recorded or sha(keep_text)}})
        )
        inputs = recipe.Inputs(self.tmp / "in" / "pgen", self.tmp / "in" / "keep", self.tmp / "in" / "pcs")
        return recipe.plan_panel("EUR", self.tmp / "out", inputs)[1]

    def test_a_matching_keep_is_accepted_and_its_hashes_returned(self) -> None:
        plan = self.inputs()
        found = recipe.require_conversion_matches(plan)
        self.assertEqual(found["chrY.keep"], sha("#IID\nHG1\n"))

    def test_a_keep_that_is_not_the_conversions_is_refused_by_name(self) -> None:
        plan = self.inputs(recorded=sha("another"))
        with self.assertRaisesRegex(recipe.RecipeRefusal, r"chrY\.keep is not the effective keep.*chrY\.conversion\.json"):
            recipe.require_conversion_matches(plan)

    def test_a_missing_conversion_record_is_refused(self) -> None:
        plan = self.inputs()
        (self.tmp / "in" / "pgen" / "EUR" / "chrY.conversion.json").unlink()
        with self.assertRaisesRegex(recipe.RecipeRefusal, "chrY.conversion.json"):
            recipe.require_conversion_matches(plan)


class TestXNeedsEverySexInItsPsam(TempCase):
    """Seam 3: the sex of every kept sample, read from the psam."""

    KEEP = "#IID\nHG1\nHG2\n"

    def plan(self, psam: str, keep: str | None = None) -> recipe.Plan:
        base = self.tmp / "in" / "pgen" / "EUR"
        base.mkdir(parents=True, exist_ok=True)
        (base / "chrX.psam").write_text(psam)
        (self.tmp / "in" / "keep").mkdir(exist_ok=True)
        (self.tmp / "in" / "keep" / "EUR.keep").write_text(keep or self.KEEP)
        inputs = recipe.Inputs(self.tmp / "in" / "pgen", self.tmp / "in" / "keep", self.tmp / "in" / "pcs")
        return recipe.plan_panel("EUR", self.tmp / "out", inputs)[0]

    def sources(self, plan: recipe.Plan) -> tuple[Path, Path]:
        staged = {target: source for source, target in plan.copies}
        return staged[plan.sex_psam], staged[Path(recipe.argv_values(plan.build, "--keep")[0])]

    def test_a_psam_with_every_sex_is_accepted(self) -> None:
        recipe.require_x_sex(*self.sources(self.plan("#IID\tSEX\nHG1\t1\nHG2\t2\n")))

    def test_a_psam_without_a_sex_column_is_refused(self) -> None:
        with self.assertRaisesRegex(recipe.RecipeRefusal, "chrX.psam.*SEX"):
            recipe.require_x_sex(*self.sources(self.plan("#IID\nHG1\nHG2\n")))

    def test_a_kept_sample_of_unknown_sex_is_refused_by_name(self) -> None:
        with self.assertRaisesRegex(recipe.RecipeRefusal, "HG2"):
            recipe.require_x_sex(*self.sources(self.plan("#IID\tSEX\nHG1\t1\nHG2\t0\n")))

    def test_a_sample_outside_the_keep_is_not_asked(self) -> None:
        recipe.require_x_sex(*self.sources(self.plan("#IID\tSEX\nHG1\t1\nHG2\t2\nOUT\t0\n")))

    def test_the_build_refuses_a_psam_without_sex_naming_it_before_anything_else(self) -> None:
        plan = self.plan("#IID\nHG1\nHG2\n")
        ran: list[object] = []
        with self.assertRaisesRegex(recipe.RecipeRefusal, r"chrX\.psam: has no SEX column"):
            recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=lambda *a: ran.append(a),
                               version="v0", environment="dev")
        self.assertEqual(ran, [])


class TestTheYStoreBuildsEndToEnd(TempCase):
    """The Y plan staged, built and recorded with a fake engine and fake copies."""

    def test_it_stages_the_conversion_beside_the_pgen_and_records_the_chromosomes(self) -> None:
        import subprocess
        from test_ld_stores import Commands, genotype_info

        base = self.tmp / "in" / "pgen" / "EUR"
        base.mkdir(parents=True)
        keep = "#IID\nHG1\n"
        for name, text in (("chrY.keep", keep), ("chrY.conversion.json", json.dumps({"provenance": {"keep_sha256": sha(keep)}}))):
            (base / name).write_text(text)
        for ext in ("pgen", "psam", "pvar"):
            (base / f"chrY.{ext}").write_text("x")
        (self.tmp / "in" / "pcs").mkdir()
        (self.tmp / "in" / "pcs" / "EUR.eigenvec").write_text("#IID\tPC1\n")
        inputs = recipe.Inputs(self.tmp / "in" / "pgen", self.tmp / "in" / "keep", self.tmp / "in" / "pcs")
        plan = recipe.plan_panel("EUR", self.tmp / "out", inputs)[1]
        commands = Commands()
        info = genotype_info()
        info["filesets"] = [{ext: {"path": f"../pgen/chrY.{ext}", "size": 1} for ext in ("pgen", "psam", "pvar")}]
        info["variant_filters"] = {"ploidy": {"chromosomes": ["Y"], "conversions": {"chrY.pgen": {
            "keep_sha256": sha(keep), "samples_sha256": sha("s")}}}}

        plan.lender.mkdir(parents=True)
        info["adjustment"]["pc_check_from"] = {
            "kind": "genotype_store", "panel_id": "hgdp1kgp-v2-EUR-main", "ancestry": "EUR",
            "samples_sha256": sha("m"), "format_version": "1", "provenance_sha256": sha("p")}

        def info_runner(argv):
            payload = lender_info() if argv[-1] == str(plan.lender) else info
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

        written = recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=commands, info_runner=info_runner,
                                     version="v0", environment="dev", size=lambda _: 1)
        self.assertEqual(commands.seen[:2], [list(plan.build), list(plan.validate)])
        self.assertTrue((self.tmp / "out" / "Y" / "pgen" / "chrY.conversion.json").is_file())
        document = record.read_document(written.path)[0]
        self.assertEqual(document["chromosomes"], ["Y"])
        self.assertEqual(document["provenance"]["ploidy"]["conversions"]["chrY.pgen"]["keep_sha256"], sha(keep))
        self.assertEqual(document["kind"], "genotype_store")
        self.assertEqual(document["provenance"]["pc_check_from"]["panel_id"], "hgdp1kgp-v2-EUR-main")


class TestTheBuildRefusesAnUnfitLenderBeforeStaging(TempCase):
    """`build_store` calls `require_lender`: a Y Store whose main Store is absent or wrong stages and runs nothing."""

    def plan(self) -> recipe.Plan:
        pgen, keep = self.tmp / "in" / "pgen" / "EUR", "#IID\nHG1\n"
        pgen.mkdir(parents=True)
        for name in [f"chrY.{e}" for e in ("pgen", "psam", "pvar")]:
            (pgen / name).write_text("x")
        (pgen / "chrY.keep").write_text(keep)
        (pgen / "chrY.conversion.json").write_text(json.dumps({"provenance": {"keep_sha256": sha(keep)}}))
        (self.tmp / "in" / "pcs").mkdir()
        (self.tmp / "in" / "pcs" / "EUR.eigenvec").write_text("#IID\n")
        inputs = recipe.Inputs(self.tmp / "in" / "pgen", self.tmp / "in" / "keep", self.tmp / "in" / "pcs")
        return recipe.plan_panel("EUR", self.tmp / "out", inputs)[1]

    def refused(self, plan: recipe.Plan, info_runner=None, pattern: str = "") -> None:
        ran: list[object] = []
        with self.assertRaisesRegex(recipe.RecipeRefusal, pattern):
            recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=lambda *a: ran.append(a),
                               info_runner=info_runner, version="v0", environment="dev")
        self.assertEqual(ran, [], "no engine command ran")
        self.assertFalse((self.tmp / "out").exists(), "nothing was staged")

    def test_an_absent_main_store_is_refused(self) -> None:
        self.refused(self.plan(), pattern="not built yet")

    def test_a_main_store_of_another_panel_is_refused(self) -> None:
        import subprocess

        plan = self.plan()
        plan.lender.mkdir(parents=True)
        self.tmp.joinpath("out").rename(self.tmp / "out-lender")  # keep the lender away from `out`
        lender = self.tmp / "out-lender" / "main" / plan.lender.name
        plan = __import__("dataclasses").replace(plan, lender=lender)

        def runner(argv):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(lender_info(**{"panel.id": "hgdp1kgp-v2-AFR-main"})), stderr="")

        ran: list[object] = []
        with self.assertRaisesRegex(recipe.RecipeRefusal, "main Store"):
            recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=lambda *a: ran.append(a),
                               info_runner=runner, version="v0", environment="dev")
        self.assertEqual(ran, [])
        self.assertFalse(plan.store.parent.exists(), "nothing was staged")


class TestMainPinsToThePublishedGenotypeStoreToo(TempCase):
    """AFR, AMR, EAS and SAS's autosome LD Stores were deleted (27 Nov 2026); their Genotype Stores
    (OGL-00008 to 00011) pin the same files, in `filesets` and `inputs`, in `<root>/hgdp1kgp-v2-<P>/`."""

    def test_the_checksums_come_from_the_genotype_stores_pins(self) -> None:
        import subprocess

        pgen = self.tmp / "in" / "pgen" / "AMR"
        pgen.mkdir(parents=True)
        for chrom in ("1", "X"):
            for ext in ("pgen", "psam", "pvar"):
                (pgen / f"chr{chrom}.{ext}").write_text(f"{chrom}{ext}")
        (self.tmp / "in" / "keep").mkdir()
        (self.tmp / "in" / "keep" / "AMR.keep").write_text("#IID\nHG1\n")
        (self.tmp / "in" / "pcs").mkdir()
        (self.tmp / "in" / "pcs" / "AMR.eigenvec").write_text("#IID\n")
        root = self.tmp / "stores"
        nested = root / "hgdp1kgp-v2-AMR" / "hgdp1kgp-v2-AMR-k10.store"
        nested.mkdir(parents=True)
        inputs = recipe.Inputs(self.tmp / "in" / "pgen", self.tmp / "in" / "keep", self.tmp / "in" / "pcs", ld_stores_root=root)
        main = recipe.plan_panel("AMR", self.tmp / "out", inputs)[0]
        main = __import__("dataclasses").replace(
            main, copies=tuple(c for c in main.copies if "chr1." in c[0].name or c[0].suffix in (".keep", ".eigenvec") or "chrX" in c[0].name))
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
        info = {
            "filesets": [{e: {"path": f"../pgen/chr1.{e}", "sha256": digest(pgen / f"chr1.{e}")} for e in ("pgen", "psam", "pvar")}],
            "inputs": [{"path": "../inputs/AMR.keep", "sha256": digest(self.tmp / "in" / "keep" / "AMR.keep")},
                       {"path": "../inputs/AMR.eigenvec", "sha256": digest(self.tmp / "in" / "pcs" / "AMR.eigenvec")}],
            "adjustment": {"pc_file": {"sha256": digest(self.tmp / "in" / "pcs" / "AMR.eigenvec")}},
        }
        asked: list[str] = []

        def runner(argv):
            asked.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(info), stderr="")

        found = recipe.staged_checksums(main, runner)
        self.assertEqual(asked, [str(nested)])
        names = {path.name: value for path, value in found.items()}
        self.assertEqual(names["chr1.pgen"], digest(pgen / "chr1.pgen"))
        self.assertEqual(names["AMR.keep"], digest(self.tmp / "in" / "keep" / "AMR.keep"))
        self.assertNotIn("chrX.pgen", names)


class TestWhatStagingChecks(TempCase):
    """Main's autosomes stay pinned to the published LD Store; its X is not; Y's keep is checked against its conversion."""

    def write(self, base: Path, names: list[str], text: str = "x") -> None:
        base.mkdir(parents=True, exist_ok=True)
        for name in names:
            (base / name).write_text(text)

    def run_build(self, plan: recipe.Plan, checks: dict):
        import subprocess
        from test_ld_stores import Commands

        seen: dict[str, str | None] = {}

        def copy(source: Path, target: Path, expected: str | None = None) -> None:
            seen[target.name] = expected
            recipe.stage_copy(source, target)

        if plan.lender is not None:
            plan.lender.mkdir(parents=True)

        def info_runner(argv):
            payload = lender_info() if argv[-1] == str(plan.lender) else checks if argv[-1] == str(plan.checksums_from) else {}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

        try:
            recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=Commands(), info_runner=info_runner,
                               version="v0", environment="dev", size=lambda _: 1, copy=copy)
        except Exception:  # the record's own refusal comes after staging, which is all these tests read
            pass
        return seen

    def test_main_pins_its_autosomes_and_not_x(self) -> None:
        pgen = self.tmp / "in" / "pgen" / "EUR"
        names = [f"chr{c}.{e}" for c in ("21", "X") for e in ("pgen", "psam", "pvar")]
        self.write(pgen, [*names, "chrX.x-male-het.json"])  # X's drop record is staged with it (opengwasdb#526)
        (pgen / "chrX.psam").write_text("#IID\tSEX\nHG1\t1\n")
        self.write(self.tmp / "in" / "keep", ["EUR.keep"], "#IID\nHG1\n")
        self.write(self.tmp / "in" / "pcs", ["EUR.eigenvec"], "#IID\n")
        inputs = recipe.Inputs(self.tmp / "in" / "pgen", self.tmp / "in" / "keep", self.tmp / "in" / "pcs",
                               ld_stores_root=self.tmp / "stores")
        main = recipe.plan_panel("EUR", self.tmp / "out", inputs)[0]
        # only chromosome 21 and X exist, so plan on them
        main = __import__("dataclasses").replace(main, copies=tuple(c for c in main.copies if c[0].name.split(".")[0] in ("chr21", "chrX") or c[0].suffix in (".keep", ".eigenvec")),
                                                 build=tuple(a for a in main.build if not (a.endswith(".pgen") and "chr21" not in a and "chrX" not in a)))
        digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        pinned = {"source": {"kind": "genotypes", "sha256": {
            **{f"chr21.{e}": digest(pgen / f"chr21.{e}") for e in ("pgen", "psam", "pvar")},
            "EUR.keep": digest(self.tmp / "in" / "keep" / "EUR.keep")}},
            "adjustment": {"pc_file": {"sha256": digest(self.tmp / "in" / "pcs" / "EUR.eigenvec")}}}
        seen = self.run_build(main, pinned)
        self.assertEqual(seen["chr21.pgen"], digest(pgen / "chr21.pgen"), "the autosomes are pinned to the LD Store")
        self.assertEqual(seen["EUR.keep"], digest(self.tmp / "in" / "keep" / "EUR.keep"))
        for name in ("chrX.pgen", "chrX.psam", "chrX.pvar", "chrX.x-male-het.json"):
            self.assertIsNone(seen[name], f"{name} is in no LD Store's source.sha256")

    def test_y_checks_its_keep_against_the_conversion_and_nothing_else(self) -> None:
        pgen = self.tmp / "in" / "pgen" / "EUR"
        keep = "#IID\nHG1\n"
        self.write(pgen, [f"chrY.{e}" for e in ("pgen", "psam", "pvar")])
        self.write(pgen, ["chrY.keep"], keep)
        self.write(pgen, ["chrY.conversion.json"], json.dumps({"provenance": {"keep_sha256": sha(keep)}}))
        self.write(self.tmp / "in" / "pcs", ["EUR.eigenvec"], "#IID\n")
        inputs = recipe.Inputs(self.tmp / "in" / "pgen", self.tmp / "in" / "keep", self.tmp / "in" / "pcs")
        seen = self.run_build(recipe.plan_panel("EUR", self.tmp / "out", inputs)[1], {})
        self.assertEqual(seen["chrY.keep"], sha(keep), "the staged keep is checked, as hashed once")
        self.assertIsNone(seen["chrY.pgen"])
        self.assertIsNone(seen["EUR.eigenvec"])


class TestTheRecordNamesChromosomesAndConversions(unittest.TestCase):
    """Seam 4."""

    def document(self, chromosomes: list[str], ploidy: dict | None, lender: dict | None = None) -> dict:
        from test_ld_stores import ogl_00009

        document = ogl_00009()
        document["chromosomes"] = chromosomes
        if ploidy is not None:
            document["provenance"] = {**document.get("provenance", {}), "ploidy": ploidy}
        if lender:
            document["provenance"] = {**document.get("provenance", {}), "pc_check_from": lender}
        return document

    def errors(self, document: dict) -> list[str]:
        return [str(e) for e in record.validate(document, Path("record.yaml"))
                if e.field == "chromosomes" or e.field.startswith(("provenance.ploidy", "provenance.pc_check_from"))]

    LENDER = {"kind": "genotype_store", "panel_id": "hgdp1kgp-v2-EUR-main", "ancestry": "EUR",
              "samples_sha256": sha("m"), "format_version": "1", "provenance_sha256": sha("p")}

    def test_the_fields_are_declared(self) -> None:
        names = {f.name for f in record.FIELDS}
        self.assertTrue({"chromosomes", "provenance.ploidy"} <= names)

    def test_a_main_store_needs_no_conversions(self) -> None:
        self.assertEqual(self.errors(self.document([*map(str, range(1, 23)), "X"], {"chromosomes": ["X"]})), [])

    def about(self, document: dict, field: str) -> list[str]:
        """The messages of the errors on exactly `field`: a test asserts on the field it is about."""
        return [e.message for e in record.validate(document, Path("record.yaml")) if e.field == field]

    CONVERSIONS = "provenance.ploidy.conversions"

    def y(self, **conversion) -> dict:
        entry = {"keep_sha256": sha("k"), "samples_sha256": sha("s"), **conversion}
        return {"chromosomes": ["Y"], "conversions": {"chrY.pgen": {k: v for k, v in entry.items() if v is not None}}}

    def test_y_must_carry_its_conversion_hashes(self) -> None:
        self.assertEqual(self.errors(self.document(["Y"], self.y(), self.LENDER)), [])
        self.assertTrue(self.about(self.document(["Y"], {"chromosomes": ["Y"]}, self.LENDER), self.CONVERSIONS),
                        "Y without its conversion")
        self.assertTrue(self.about(self.document(["Y"], self.y(keep_sha256="nope"), self.LENDER), self.CONVERSIONS))

    def test_a_conversions_samples_hash_is_required_too(self) -> None:
        self.assertTrue(self.about(self.document(["Y"], self.y(samples_sha256="nope"), self.LENDER), self.CONVERSIONS),
                        "a bad samples_sha256")
        self.assertTrue(self.about(self.document(["Y"], self.y(samples_sha256=None), self.LENDER), self.CONVERSIONS),
                        "no samples_sha256")

    def test_y_and_mt_name_the_main_store_they_borrowed_from(self) -> None:
        lender = "provenance.pc_check_from"
        self.assertTrue(self.about(self.document(["Y"], self.y()), lender), "no lender")
        self.assertTrue(self.about(self.document(["Y"], self.y(), {**self.LENDER, "provenance_sha256": "nope"}),
                                   f"{lender}.provenance_sha256"))
        self.assertTrue(self.about(self.document(["Y"], self.y(), {k: v for k, v in self.LENDER.items() if k != "panel_id"}),
                                   lender))
        self.assertEqual(self.errors(self.document(["Y"], self.y(), self.LENDER)), [])

    def test_a_store_with_an_autosome_borrows_no_check(self) -> None:
        self.assertTrue(self.about(self.document([*map(str, range(1, 23)), "X"], {"chromosomes": ["X"]}, self.LENDER),
                                   "provenance.pc_check_from"))
        self.assertTrue(self.about(self.document(["1"], None, self.LENDER), "provenance.pc_check_from"))

    def test_chromosomes_must_agree_with_the_provenance(self) -> None:
        # each document carries a lender and good conversion hashes, so only the disagreement can fail it
        x_for_y = self.document(["X"], self.y(), self.LENDER)
        self.assertTrue(any("disagrees" in m for m in self.about(x_for_y, "chromosomes")), "X recorded, Y built")
        y_no_ploidy = self.document(["Y"], None, self.LENDER)
        self.assertTrue(any("disagrees" in m for m in self.about(y_no_ploidy, "chromosomes")), "Y recorded, no ploidy")
        doc = self.document(["Y"], self.y(), self.LENDER)
        del doc["chromosomes"]
        self.assertTrue(any("is absent" in m for m in self.about(doc, "chromosomes")),
                        "ploidy says Y but chromosomes is absent: it would read as the autosomes")

    def test_the_writer_derives_chromosomes_from_the_provenance(self) -> None:
        from ld_registry.provenance import chromosomes_of
        from test_ld_stores import genotype_info

        info = genotype_info()
        self.assertIsNone(chromosomes_of({k: v for k, v in info.items() if k != "filesets"}), "autosomes: absent")
        info["filesets"] = [{e: {"path": f"../pgen/chr{c}.{e}", "size": 1} for e in ("pgen", "psam", "pvar")}
                            for c in (*range(1, 23), "X")]
        self.assertEqual(chromosomes_of(info), [*map(str, range(1, 23)), "X"])
        info["filesets"] = [{e: {"path": f"../pgen/chrMT.{e}", "size": 1} for e in ("pgen", "psam", "pvar")}]
        self.assertEqual(chromosomes_of(info), ["MT"])

    def test_a_chromosome_is_one_the_panel_holds(self) -> None:
        self.assertTrue(self.about(self.document(["Z"], None), "chromosomes"))

    def test_the_writer_reads_ploidy_from_the_stores_provenance(self) -> None:
        from ld_registry.provenance import record_provenance
        from test_ld_stores import genotype_info

        info = genotype_info()
        info["variant_filters"] = {"ploidy": {"chromosomes": ["Y"], "conversions": {"chrY.pgen": {
            "keep_sha256": sha("k"), "samples_sha256": sha("s")}}}}
        self.assertEqual(record_provenance(info)["ploidy"]["chromosomes"], ["Y"])
        self.assertNotIn("ploidy", record_provenance(genotype_info()))


class TestTheTool(TempCase):
    def run_tool(self, *args: str):
        import subprocess
        root = Path(__file__).resolve().parents[2]
        return subprocess.run([sys.executable, str(root / "tools" / "ld-stores" / "ld_stores.py"), *args],
                              capture_output=True, text=True, check=False, cwd=root)

    def test_the_cli_names_a_missing_byte_genome_or_sidecar(self) -> None:
        genome = self.tmp / "hg38.bytes"
        for missing in (genome, self.tmp / "hg38.bytes.json"):
            with self.subTest(missing=missing):
                done = self.run_tool("build", "--kind", "genotype_store", "--store", "main", "--panel", "EUR",
                                     "--out", str(self.tmp / "o"), "--ld-id", "OGL-00099", "--byte-genome", str(genome))
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(f"missing Byte Genome", done.stderr)
                self.assertIn(str(missing), done.stderr)
                genome.touch()

    def test_a_store_is_a_genotype_store(self) -> None:
        done = self.run_tool("build", "--kind", "ld_store", "--store", "Y", "--panel", "EUR",
                             "--out", str(self.tmp / "o"), "--ld-id", "OGL-00099")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("genotype_store", done.stderr)

    def test_ld_stores_root_is_refused_with_y_and_mt(self) -> None:
        for store in ("Y", "MT"):
            done = self.run_tool("build", "--kind", "genotype_store", "--store", store, "--panel", "EUR",
                                 "--out", str(self.tmp / "o"), "--ld-id", "OGL-00099", "--ld-stores-root", str(self.tmp))
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("--ld-stores-root", done.stderr)

    def test_y_with_a_keep_that_is_not_its_conversions_is_refused_before_the_engine_runs(self) -> None:
        base = self.tmp / "pgen" / "EUR"
        base.mkdir(parents=True)
        (base / "chrY.keep").write_text("#IID\nHG1\n")
        (base / "chrY.conversion.json").write_text(json.dumps({"provenance": {"keep_sha256": sha("else")}}))
        for ext in ("pgen", "psam", "pvar"):
            (base / f"chrY.{ext}").write_text("x")
        (self.tmp / "pcs").mkdir()
        (self.tmp / "pcs" / "EUR.eigenvec").write_text("#IID\n")
        # A Byte Genome and its sidecar, so the host's default (absent on CI) is not what refuses.
        genome = self.tmp / "hg38.bytes"
        genome.touch()
        (self.tmp / "hg38.bytes.json").touch()
        done = self.run_tool("build", "--kind", "genotype_store", "--store", "Y", "--panel", "EUR",
                             "--out", str(self.tmp / "o"), "--ld-id", "OGL-00099", "--pgen-root", str(self.tmp / "pgen"),
                             "--pcs-root", str(self.tmp / "pcs"), "--byte-genome", str(genome))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("chrY.conversion.json", done.stderr)
        self.assertFalse((self.tmp / "o").exists())


if __name__ == "__main__":
    unittest.main()
