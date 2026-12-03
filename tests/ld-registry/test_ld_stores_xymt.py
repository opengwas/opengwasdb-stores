#!/usr/bin/env python3
"""The HGDP+1kGP recipe builds one Genotype Store per ancestry (opengwas/opengwasdb#538; ADR 0113).

A panel's recipe is one Genotype Store: chromosomes 1 to 22, X with its PARs, Y and MT on one sample
axis over the unrelated keep, Y and MT each staged with its conversion record and Effective Keep beside
it. `--store main|Y|MT` is refused. Every test runs a fake engine; none builds.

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


class TestOneStoreAPanel(unittest.TestCase):
    """Seam 1: one engine build whose inputs include Y and MT with their Effective Keeps."""

    def setUp(self) -> None:
        self.plan = recipe.plan_build("genotype_store", "EUR", OUT, HOST)

    def test_the_explicit_byte_genome_is_rendered_in_the_build_and_record(self) -> None:
        genome = Path("/references/GRCh38 reference.bytes")
        inputs = recipe.Inputs(Path("/pgen"), Path("/keeps"), Path("/pcs"), byte_genome=genome)
        plan = recipe.plan_build("genotype_store", "EUR", Path("/out"), inputs)
        self.assertEqual(recipe.argv_values(plan.build, "--byte-genome"), [str(genome)])
        section = recipe.rebuild_section(plan.commands, "fixture", "dev", plan.script)
        self.assertEqual(recipe.argv_values(shlex.split(section["commands"][0]), "--byte-genome"), [str(genome)])
        self.assertNotIn("--byte-genome", plan.validate)

    def test_it_holds_the_autosomes_x_y_and_mt(self) -> None:
        self.assertEqual(self.plan.chromosomes, (*map(str, range(1, 23)), "X", "Y", "MT"))
        self.assertEqual(self.plan.kind, "genotype_store")
        staged = OUT / "pgen"
        self.assertEqual(
            recipe.argv_values(self.plan.build, "--pgen"),
            [str(staged / f"chr{c}.pgen") for c in (*range(1, 23), "X", "Y", "MT")],
        )
        self.assertEqual(self.plan.build.count("--genotypes"), 1)
        self.assertEqual(self.plan.script, "opengwasdb ld build --genotypes")

    def test_it_reads_the_unrelated_keep_and_the_panels_pcs_once(self) -> None:
        self.assertEqual(recipe.argv_values(self.plan.build, "--keep"), [str(OUT / "inputs" / "EUR.keep")])
        self.assertEqual(recipe.argv_values(self.plan.build, "--pcs"), [str(OUT / "inputs" / "EUR.eigenvec")])
        self.assertIn((HOST.keep_root / "EUR.keep", OUT / "inputs" / "EUR.keep"), self.plan.copies)
        self.assertEqual(self.plan.sex_psam, OUT / "pgen" / "chrX.psam")

    def test_y_and_mt_are_staged_with_their_effective_keep_and_conversion_beside_them(self) -> None:
        for chrom in ("Y", "MT"):
            with self.subTest(chrom=chrom):
                for name in (f"chr{chrom}.keep", f"chr{chrom}.conversion.json"):
                    self.assertIn((PGEN / name, OUT / "pgen" / name), self.plan.copies)
                self.assertIn((PGEN / f"chr{chrom}.keep", PGEN / f"chr{chrom}.conversion.json"), self.plan.conversions)
        # the engine's `--keep` is never a conversion's: only the ancestry's keep is passed
        self.assertEqual(len(recipe.argv_values(self.plan.build, "--keep")), 1)

    def test_x_is_staged_with_its_drop_record(self) -> None:
        self.assertIn((PGEN / "chrX.x-male-het.json", OUT / "pgen" / "chrX.x-male-het.json"), self.plan.copies)

    def test_there_is_no_lender_and_no_borrowed_check(self) -> None:
        self.assertNotIn("--pc-check-from", self.plan.build)
        self.assertFalse(hasattr(recipe, "require_lender"))
        self.assertFalse(hasattr(recipe, "plan_panel"))

    def test_the_flags_are_one_stores(self) -> None:
        for flag, value in (("--r-scale", "511"), ("--t-partner", "0.01"), ("--k", "10"), ("--mac-min", "20"),
                            ("--ancestry", "EUR"), ("--panel-id", "hgdp1kgp-v2-EUR")):
            self.assertEqual(recipe.argv_values(self.plan.build, flag), [value], flag)
        self.assertNotIn("--mac-min-haploid", self.plan.build)  # the engine's own default floor applies

    def test_it_is_named_for_the_panel_and_validates(self) -> None:
        self.assertEqual(self.plan.store, OUT / "hgdp1kgp-v2-EUR-k10.store")
        self.assertEqual(self.plan.validate[:3], ("opengwasdb", "ld", "validate"))
        self.assertEqual(self.plan.validate[-1], str(self.plan.store))

    def test_the_ld_store_recipe_is_unchanged(self) -> None:
        plan = recipe.plan_build("ld_store", "EUR", OUT, HOST)
        self.assertEqual(plan.chromosomes, tuple(map(str, range(1, 23))))
        self.assertIsNone(plan.sex_psam)
        self.assertEqual(plan.copies, ())
        self.assertNotIn("--genotypes", plan.build)

    def test_a_proof_build_restricts_the_chromosomes(self) -> None:
        plan = recipe.plan_build("genotype_store", "EUR", OUT, recipe.restrict(HOST, ["22", "Y", "MT"]))
        self.assertEqual(plan.chromosomes, ("22", "Y", "MT"))
        self.assertIsNone(plan.sex_psam)
        self.assertEqual([Path(p).name for p in recipe.argv_values(plan.build, "--pgen")], ["chr22.pgen", "chrY.pgen", "chrMT.pgen"])
        for bad in (["Z"], ["22", "22"], []):
            with self.subTest(bad=bad), self.assertRaises(recipe.RecipeRefusal):
                recipe.restrict(HOST, bad)


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


def write(base: Path, names: list[str], text: str = "x") -> None:
    base.mkdir(parents=True, exist_ok=True)
    for name in names:
        (base / name).write_text(text)


def one_store_inputs(tmp: Path, chromosomes: list[str], keep: str = "#IID\nHG1\n", sex: str = "#IID\tSEX\nHG1\t1\n"):
    """A panel EUR with a fileset for each of `chromosomes`, Y and MT with their conversion and Effective Keep,
    X with its drop record; returns the restricted Inputs and the Y/MT keep text."""
    pgen = tmp / "in" / "pgen" / "EUR"
    for chrom in chromosomes:
        write(pgen, [f"chr{chrom}.{e}" for e in ("pgen", "psam", "pvar")], f"{chrom}")
        if chrom in ("Y", "MT"):
            write(pgen, [f"chr{chrom}.keep"], keep)
            write(pgen, [f"chr{chrom}.conversion.json"], json.dumps({"provenance": {"keep_sha256": sha(keep)}}))
        if chrom == "X":
            write(pgen, ["chrX.x-male-het.json"], "{}")
            write(pgen, ["chrX.psam"], sex)
    write(tmp / "in" / "keep", ["EUR.keep"], keep)
    write(tmp / "in" / "pcs", ["EUR.eigenvec"], "#IID\n")
    inputs = recipe.Inputs(tmp / "in" / "pgen", tmp / "in" / "keep", tmp / "in" / "pcs", ld_stores_root=tmp / "stores")
    return recipe.restrict(inputs, chromosomes)


class TestAHaploidInputsKeepMatchesItsConversion(TempCase):
    """Y's and MT's Effective Keep must be the one its conversion record hashes."""

    def plan(self, recorded: str | None = None, keep_text: str = "#IID\nHG1\n") -> recipe.Plan:
        inputs = one_store_inputs(self.tmp, ["22", "Y"], keep_text)
        (self.tmp / "in" / "pgen" / "EUR" / "chrY.conversion.json").write_text(
            json.dumps({"chromosome": "Y", "provenance": {"keep_sha256": recorded or sha(keep_text)}}))
        return recipe.plan_build("genotype_store", "EUR", self.tmp / "out", inputs)

    def test_a_matching_keep_is_accepted_and_its_hashes_returned(self) -> None:
        found = recipe.require_conversion_matches(self.plan())
        self.assertEqual(found["chrY.keep"], sha("#IID\nHG1\n"))

    def test_a_keep_that_is_not_the_conversions_is_refused_by_name(self) -> None:
        with self.assertRaisesRegex(recipe.RecipeRefusal, r"chrY\.keep is not the effective keep.*chrY\.conversion\.json"):
            recipe.require_conversion_matches(self.plan(recorded=sha("another")))

    def test_a_missing_conversion_record_is_refused(self) -> None:
        plan = self.plan()
        (self.tmp / "in" / "pgen" / "EUR" / "chrY.conversion.json").unlink()
        with self.assertRaisesRegex(recipe.RecipeRefusal, "chrY.conversion.json"):
            recipe.require_conversion_matches(plan)


class TestXNeedsEverySexInItsPsam(TempCase):
    """The sex of every kept sample, read from X's psam."""

    KEEP = "#IID\nHG1\nHG2\n"

    def sources(self, psam: str) -> tuple[Path, Path]:
        plan = recipe.plan_build("genotype_store", "EUR", self.tmp / "out",
                                 one_store_inputs(self.tmp, ["22", "X"], self.KEEP, psam))
        staged = {target: source for source, target in plan.copies}
        return staged[plan.sex_psam], staged[Path(recipe.argv_values(plan.build, "--keep")[0])]

    def test_a_psam_with_every_sex_is_accepted(self) -> None:
        recipe.require_x_sex(*self.sources("#IID\tSEX\nHG1\t1\nHG2\t2\n"))

    def test_a_psam_without_a_sex_column_is_refused(self) -> None:
        with self.assertRaisesRegex(recipe.RecipeRefusal, "chrX.psam.*SEX"):
            recipe.require_x_sex(*self.sources("#IID\nHG1\nHG2\n"))

    def test_a_kept_sample_of_unknown_sex_is_refused_by_name(self) -> None:
        with self.assertRaisesRegex(recipe.RecipeRefusal, "HG2"):
            recipe.require_x_sex(*self.sources("#IID\tSEX\nHG1\t1\nHG2\t0\n"))

    def test_a_sample_outside_the_keep_is_not_asked(self) -> None:
        recipe.require_x_sex(*self.sources("#IID\tSEX\nHG1\t1\nHG2\t2\nOUT\t0\n"))

    def test_the_build_refuses_a_psam_without_sex_naming_it_before_anything_else(self) -> None:
        inputs = one_store_inputs(self.tmp, ["22", "X"], self.KEEP, "#IID\nHG1\nHG2\n")
        plan = recipe.plan_build("genotype_store", "EUR", self.tmp / "out", inputs)
        ran: list[object] = []
        with self.assertRaisesRegex(recipe.RecipeRefusal, r"chrX\.psam: has no SEX column"):
            recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=lambda *a: ran.append(a),
                               version="v0", environment="dev")
        self.assertEqual(ran, [])


class TestTheBuildRefusesAMissingInputBeforeStaging(TempCase):
    def test_a_y_fileset_with_no_effective_keep_stages_nothing(self) -> None:
        inputs = one_store_inputs(self.tmp, ["22", "Y"])
        (self.tmp / "in" / "pgen" / "EUR" / "chrY.keep").unlink()
        plan = recipe.plan_build("genotype_store", "EUR", self.tmp / "out", inputs)
        ran: list[object] = []
        with self.assertRaisesRegex(recipe.RecipeRefusal, "chrY.keep"):
            recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=lambda *a: ran.append(a),
                               version="v0", environment="dev")
        self.assertEqual(ran, [])
        self.assertFalse((self.tmp / "out").exists())


class TestWhatStagingChecks(TempCase):
    """The autosomes stay pinned to the published LD Store; X, Y and MT are not in it; the Effective Keeps are
    checked against their conversions."""

    def run_build(self, plan: recipe.Plan, checks: dict):
        import subprocess
        from test_ld_stores import Commands

        seen: dict[str, str | None] = {}

        def copy(source: Path, target: Path, expected: str | None = None) -> None:
            seen[target.name] = expected
            recipe.stage_copy(source, target)

        def info_runner(argv):
            payload = checks if argv[-1] == str(plan.checksums_from) else {}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

        try:
            recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=Commands(), info_runner=info_runner,
                               version="v0", environment="dev", size=lambda _: 1, copy=copy)
        except Exception:  # the record's own refusal comes after staging, which is all these tests read
            pass
        return seen

    def test_the_autosomes_are_pinned_and_x_y_mt_are_not(self) -> None:
        inputs = one_store_inputs(self.tmp, ["21", "X", "Y", "MT"])
        plan = recipe.plan_build("genotype_store", "EUR", self.tmp / "out", inputs)
        pgen = self.tmp / "in" / "pgen" / "EUR"
        digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        pinned = {"source": {"kind": "genotypes", "sha256": {
            **{f"chr21.{e}": digest(pgen / f"chr21.{e}") for e in ("pgen", "psam", "pvar")},
            "EUR.keep": digest(self.tmp / "in" / "keep" / "EUR.keep")}},
            "adjustment": {"pc_file": {"sha256": digest(self.tmp / "in" / "pcs" / "EUR.eigenvec")}}}
        seen = self.run_build(plan, pinned)
        self.assertEqual(seen["chr21.pgen"], digest(pgen / "chr21.pgen"), "the autosomes are pinned to the LD Store")
        self.assertEqual(seen["EUR.keep"], digest(self.tmp / "in" / "keep" / "EUR.keep"))
        for chrom in ("X", "Y", "MT"):
            for ext in ("pgen", "psam", "pvar"):
                self.assertIsNone(seen[f"chr{chrom}.{ext}"], f"chr{chrom}.{ext} is in no LD Store's source.sha256")
        for chrom in ("Y", "MT"):
            self.assertEqual(seen[f"chr{chrom}.keep"], sha("#IID\nHG1\n"), "an Effective Keep is checked against its conversion")
            self.assertIsNone(seen[f"chr{chrom}.conversion.json"])
        self.assertIsNone(seen["chrX.x-male-het.json"])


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


ONE_STORE_INFO = Path(__file__).parent / "fixtures" / "ld-info-one-store-eur-chr22-y-mt.json"


def one_store_info() -> dict:
    """The one-Store EUR proof's `opengwasdb ld info` (chromosomes 22, Y and MT, format 0.3.0), real engine output of
    2 December 2026 with each mask's sample positions trimmed (the registry reads neither)."""
    return json.loads(ONE_STORE_INFO.read_text(encoding="utf-8"))


class TestTheRecordHoldsOneStorePerAncestry(TempCase):
    """Seam 3: one Genotype Store per ancestry, each chromosome's n and the Byte Genome's digest, from the engine's provenance."""

    def written(self, info: dict) -> dict:
        import subprocess
        from ld_registry import writer
        import yaml

        store = self.tmp / "store"
        for fileset in info["filesets"]:
            for ext in ("pgen", "psam", "pvar"):
                path = (store / fileset[ext]["path"]).resolve()
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("wb") as handle:
                    handle.truncate(fileset[ext]["size"])
        store.mkdir(exist_ok=True)

        def runner(argv):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(info), stderr="")

        try:
            done = writer.write_record(self.tmp / "ld", "OGL-00099", store, runner=runner, size=lambda _: 1,
                                       measure_links=lambda _: {})
        except writer.WriterRefusal as refused:
            self.fail(f"a valid receipt was refused registration: {refused}")
        return yaml.safe_load(done.path.read_text(encoding="utf-8"))

    def test_it_records_each_chromosomes_n_and_the_byte_genome_digest(self) -> None:
        document = self.written(one_store_info())
        self.assertEqual(document["chromosomes"], ["22", "Y", "MT"])
        self.assertEqual(document["provenance"]["chromosome_n"], {"22": 665, "Y": 264, "MT": 514})
        self.assertEqual(document["provenance"]["n"], 665)
        self.assertEqual(
            document["provenance"]["cpra_normal_form"]["sequence"]["digest"],
            "263979d2475a76b5396c58dbeee0138d3548cf5011f53f2189662466c789e258")
        self.assertNotIn("pc_check_from", document["provenance"])
        self.assertEqual({e.field for e in record.validate(document, Path("record.yaml"))
                          if e.field.startswith(("chromosomes", "provenance"))}, set())

    def test_a_0_3_0_store_must_name_each_chromosomes_n(self) -> None:
        document = self.written(one_store_info())
        for change, message in (
            (lambda p: p.pop("chromosome_n"), "required"),
            (lambda p: p["chromosome_n"].pop("Y"), "chromosomes"),
            (lambda p: p["chromosome_n"].update({"X": 665}), "chromosomes"),
            (lambda p: p["chromosome_n"].update({"Y": 0}), "whole number"),
            (lambda p: p["chromosome_n"].update({"Y": 666}), "more than"),
            (lambda p: p["cpra_normal_form"]["sequence"].pop("digest"), "digest"),
        ):
            broken = json.loads(json.dumps(document))
            change(broken["provenance"])
            with self.subTest(message=message):
                found = [str(e) for e in record.validate(broken, Path("record.yaml"))
                         if e.field.startswith(("provenance.chromosome_n", "provenance.cpra_normal_form"))]
                self.assertTrue(any(message in m for m in found), found)


class TestMembershipComesFromTheEnginesChromosomeMap(TempCase):
    """Fix round 1, item 1 (ADR 0113 D1): the Store's chromosomes and their n are the engine's `chromosomes` map."""

    def test_a_differently_named_pgen_still_registers_its_chromosome(self) -> None:
        info = one_store_info()
        for fileset in info["filesets"]:
            for ext in ("pgen", "psam", "pvar"):
                fileset[ext]["path"] = fileset[ext]["path"].replace("chr22", "part-a")
        document = TestTheRecordHoldsOneStorePerAncestry.written(self, info)
        self.assertEqual(document["chromosomes"], ["22", "Y", "MT"])
        self.assertEqual(document["provenance"]["chromosome_n"], {"22": 665, "Y": 264, "MT": 514})

    def test_a_pinned_fileset_the_map_lacks_is_not_a_chromosome_of_the_store(self) -> None:
        """A fileset whose every variant was filtered out is pinned but holds no chromosome the map names."""
        info = one_store_info()
        del info["chromosomes"]["MT"]
        info["variant_filters"]["ploidy"]["chromosomes"] = ["Y"]  # the engine's ploidy lists what the Store holds
        document = TestTheRecordHoldsOneStorePerAncestry.written(self, info)
        self.assertEqual(document["chromosomes"], ["22", "Y"])
        self.assertEqual(set(document["provenance"]["chromosome_n"]), {"22", "Y"})
        self.assertEqual([str(e) for e in record.validate(document, Path("record.yaml"))
                          if e.field in ("chromosomes", "provenance.chromosome_n")], [])


class TestAMixedKeyIsAFindingNotACrash(unittest.TestCase):
    """Fix round 1, item 2: an unquoted `21: 665` beside quoted keys is a named finding."""

    def test_an_integer_key_is_refused_by_name(self) -> None:
        document = TestTheRecordNamesChromosomesAndConversions().document(["22", "Y"], {"chromosomes": ["Y"]}, None)
        document["provenance"].update({"format_version": "0.3.0", "n": 665, "chromosome_n": {"22": 665, 21: 665, "Y": 264}})
        try:
            errors = record.validate(document, Path("record.yaml"))
        except TypeError as crash:
            self.fail(f"validation crashed instead of naming the key: {crash}")
        found = [str(e) for e in errors if e.field == "provenance.chromosome_n"]
        self.assertTrue(any("21" in m for m in found), found)


class ToolCase(TempCase):
    """Runs the CLI as a person does, with `--plan-only`: the one engine build it would make, printed as JSON."""

    def captured_plan(self, *args: str, kind: str = "genotype_store") -> dict:
        done = TestTheTool.run_tool(self, "build", "--kind", kind, "--panel", "EUR", "--plan-only", "--out", str(self.tmp / "o"),
                                    "--ld-id", "OGL-00099", "--ld-root", str(self.tmp / "ld"), *args)
        self.assertEqual(done.returncode, 0, done.stderr)
        plan = json.loads(done.stdout)
        self.assertEqual(len(plan["commands"]), 2, "one engine build and its validation")
        self.assertEqual(plan["commands"][0][:3], ["opengwasdb", "ld", "build"])
        self.assertFalse((self.tmp / "o").exists() or (self.tmp / "ld").exists(), "nothing staged or written")
        return plan


class TestRegressionsTheMutationsFound(ToolCase):
    """Fix round 1, item 3: each of these failed under the mutation named."""

    def test_the_default_cli_build_is_the_one_store_with_both_effective_keeps(self) -> None:
        plan = self.captured_plan()
        pgens = [Path(p).name for p in recipe.argv_values(plan["commands"][0], "--pgen")]
        self.assertEqual(pgens, [f"chr{c}.pgen" for c in (*range(1, 23), "X", "Y", "MT")])
        self.assertEqual(plan["chromosomes"], [*map(str, range(1, 23)), "X", "Y", "MT"])
        staged = {Path(target).name for _, target in plan["copies"]}
        for name in ("chrY.keep", "chrMT.keep", "chrY.conversion.json", "chrMT.conversion.json", "chrX.x-male-het.json"):
            self.assertIn(name, staged)
        self.assertEqual(len(recipe.argv_values(plan["commands"][0], "--keep")), 1, "only the ancestry's keep is passed")

    def test_a_0_3_0_record_missing_its_whole_cpra_mapping_is_invalid(self) -> None:
        document = self.written_document()
        del document["provenance"]["cpra_normal_form"]
        found = [e.field for e in record.validate(document, Path("record.yaml")) if e.field.startswith("provenance.cpra_normal_form")]
        self.assertIn("provenance.cpra_normal_form.sequence.digest", found)

    def written_document(self) -> dict:
        case = TestTheRecordHoldsOneStorePerAncestry()
        case.tmp = self.tmp
        case.fail = self.fail
        return case.written(one_store_info())

    def test_a_real_0_1_0_genotype_record_is_valid_without_chromosome_n(self) -> None:
        import yaml

        fixture = Path(__file__).parent / "fixtures" / "record-ogl-00009-genotype-0.1.0.yaml"
        document = yaml.safe_load(fixture.read_text(encoding="utf-8"))
        self.assertEqual((document["kind"], document["provenance"]["format_version"]), ("genotype_store", "0.1.0"))
        found = [str(e) for e in record.validate(document, Path("OGL-00009") / "record.yaml")]
        self.assertEqual(found, [])


class TestChromosomesIsForGenotypeStoreProofsOnly(ToolCase):
    """Fix round 1, item 4: `--chromosomes` never changes an LD Store, and a proof never lands in the tracked registry."""

    def refused(self, *args: str) -> str:
        done = TestTheTool.run_tool(self, "build", "--panel", "EUR", "--out", str(self.tmp / "o"), "--ld-id", "OGL-00099", *args)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertFalse((self.tmp / "o").exists())
        return done.stderr

    def test_it_is_refused_for_an_ld_store(self) -> None:
        self.assertIn("genotype_store", self.refused("--kind", "ld_store", "--chromosomes", "22", "--ld-root", str(self.tmp / "ld")))

    def test_a_proof_build_names_a_scratch_registry(self) -> None:
        message = self.refused("--kind", "genotype_store", "--chromosomes", "22,Y,MT")
        self.assertIn("--ld-root", message)

    def test_a_proof_build_cannot_write_into_the_tracked_registry(self) -> None:
        from ld_registry import REPO_ROOT, record as rec

        tracked = REPO_ROOT / rec.LD_ROOT
        for root in (tracked, tracked / "OGL-00099", tracked / ".." / "ld"):
            with self.subTest(root=str(root)):
                message = self.refused("--kind", "genotype_store", "--chromosomes", "22,Y,MT", "--ld-root", str(root))
                self.assertIn("stores/ld", message)

    def test_a_proof_build_with_a_registry_is_planned(self) -> None:
        plan = self.captured_plan("--chromosomes", "22,Y,MT")
        self.assertEqual(plan["chromosomes"], ["22", "Y", "MT"])


class TestAStoreMissingAPlannedChromosomeIsNotRegistered(TempCase):
    """Fix round 2, item 1: a small ancestry can lose all of Y's or MT's variants to MAC filtering; the engine then
    writes a valid Store without it, and the recipe must not register that as the Store it planned."""

    def build(self, drop: tuple[str, ...], planned: list[str]):
        import subprocess
        from test_ld_stores import Commands

        info = one_store_info()
        for chrom in drop:
            info["chromosomes"].pop(chrom)
        plan = recipe.plan_build("genotype_store", "EUR", self.tmp / "out", one_store_inputs(self.tmp, planned))

        pgen = self.tmp / "in" / "pgen" / "EUR"
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
        pinned = {"source": {"kind": "genotypes", "sha256": {
            **{f"chr22.{e}": digest(pgen / f"chr22.{e}") for e in ("pgen", "psam", "pvar")},
            "EUR.keep": digest(self.tmp / "in" / "keep" / "EUR.keep")}},
            "adjustment": {"pc_file": {"sha256": digest(self.tmp / "in" / "pcs" / "EUR.eigenvec")}}}

        def info_runner(argv):
            payload = info if argv[-1] == str(plan.store) else pinned
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

        def build():
            try:
                return recipe.build_store(plan, self.tmp / "ld", "OGL-00099", run=Commands(), info_runner=info_runner,
                                          version="v0", environment="dev", size=lambda _: 1)
            except recipe.RecipeRefusal:
                raise
            except Exception as error:  # the writer, past the point the recipe should have refused
                self.fail(f"the build went on to register the Store: {error}")

        return info, plan, build

    def test_a_build_whose_mt_has_no_variants_is_refused_naming_mt(self) -> None:
        _, _, build = self.build(("MT",), ["22", "Y", "MT"])
        with self.assertRaisesRegex(recipe.RecipeRefusal, r"\bMT\b"):
            build()
        self.assertFalse((self.tmp / "ld" / "OGL-00099").exists(), "no record is written")

    def test_every_missing_chromosome_is_named(self) -> None:
        _, _, build = self.build(("Y", "MT"), ["22", "Y", "MT"])
        with self.assertRaises(recipe.RecipeRefusal) as caught:
            build()
        self.assertRegex(str(caught.exception), r"\bY\b")
        self.assertRegex(str(caught.exception), r"\bMT\b")

    def test_a_proof_is_judged_against_its_own_requested_list(self) -> None:
        info, plan, _ = self.build((), ["22", "Y"])
        self.assertEqual(plan.chromosomes, ("22", "Y"))
        recipe.require_planned_chromosomes(plan, info)  # the Store also holds MT; the proof did not ask for it
        info["chromosomes"].pop("22")
        with self.assertRaisesRegex(recipe.RecipeRefusal, r"\b22\b"):
            recipe.require_planned_chromosomes(plan, info)


class TestAProofKeepsTheRecipesPanelId(unittest.TestCase):
    """Fix round 1, item 4: a 0.3.0 chr22 + Y + MT Store is `hgdp1kgp-v2-EUR`; legacy ids are not inferred from ploidy."""

    def panel_problems(self, info: dict) -> list[str]:
        from ld_registry import compare

        return [p for p in compare.provenance_problems(info) if p.startswith("panel.id")]

    def test_the_one_store_proof_is_accepted_under_the_recipes_id(self) -> None:
        self.assertEqual(self.panel_problems(one_store_info()), [])

    def test_a_0_3_0_store_of_one_non_autosome_is_not_mistaken_for_a_legacy_y_store(self) -> None:
        for chromosomes in (["X"], ["Y"], ["MT"]):
            info = one_store_info()
            info["variant_filters"]["ploidy"]["chromosomes"] = chromosomes
            with self.subTest(chromosomes=chromosomes):
                self.assertEqual(info["format_version"], "0.3.0")
                self.assertEqual(self.panel_problems(info), [])

    def test_a_three_store_main_y_or_mt_keeps_its_suffix(self) -> None:
        for chromosomes, suffix in ((["X"], "main"), (["Y"], "Y"), (["MT"], "MT")):
            info = one_store_info()
            info["format_version"] = "0.2.0"
            info["variant_filters"]["ploidy"]["chromosomes"] = chromosomes
            info["panel"]["id"] = f"hgdp1kgp-v2-EUR-{suffix}"
            with self.subTest(suffix=suffix):
                self.assertEqual(self.panel_problems(info), [])
                info["panel"]["id"] = "hgdp1kgp-v2-EUR"
                self.assertTrue(self.panel_problems(info))


class TestPreflightChecksTheInputsAndBuildsNothing(ToolCase):
    """Fix round 1, item 5: `--preflight` runs every input check of a build and stages and runs nothing."""

    def plan(self, chromosomes=("21", "X", "Y", "MT")) -> recipe.Plan:
        inputs = one_store_inputs(self.tmp, list(chromosomes))
        return recipe.plan_build("genotype_store", "EUR", self.tmp / "out", inputs)

    def info(self, plan: recipe.Plan):
        import subprocess

        pgen = self.tmp / "in" / "pgen" / "EUR"
        digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        pinned = {"source": {"kind": "genotypes", "sha256": {
            **{f"chr21.{e}": digest(pgen / f"chr21.{e}") for e in ("pgen", "psam", "pvar")},
            "EUR.keep": digest(self.tmp / "in" / "keep" / "EUR.keep")}},
            "adjustment": {"pc_file": {"sha256": digest(self.tmp / "in" / "pcs" / "EUR.eigenvec")}}}
        return lambda argv: subprocess.CompletedProcess(argv, 0, stdout=json.dumps(pinned), stderr="")

    def test_a_complete_panel_passes_and_nothing_is_staged(self) -> None:
        plan = self.plan()
        checked = recipe.preflight(plan, self.tmp / "ld", "OGL-00099", info_runner=self.info(plan), version="v0", environment="dev")
        self.assertGreater(len(checked), 10, "every input is named")
        self.assertIn(self.tmp / "in" / "pgen" / "EUR" / "chrX.x-male-het.json", checked)
        self.assertFalse((self.tmp / "out").exists())
        self.assertFalse((self.tmp / "ld").exists())

    def test_a_missing_x_drop_record_is_refused_by_name(self) -> None:
        plan = self.plan()
        (self.tmp / "in" / "pgen" / "EUR" / "chrX.x-male-het.json").unlink()
        with self.assertRaisesRegex(recipe.RecipeRefusal, r"chrX\.x-male-het\.json"):
            recipe.preflight(plan, self.tmp / "ld", "OGL-00099", info_runner=self.info(plan), version="v0", environment="dev")

    def test_an_autosome_that_is_not_the_pinned_one_is_refused(self) -> None:
        plan = self.plan()
        info = self.info(plan)
        (self.tmp / "in" / "pgen" / "EUR" / "chr21.pvar").write_text("changed")
        with self.assertRaisesRegex(recipe.RecipeRefusal, r"chr21\.pvar"):
            recipe.preflight(plan, self.tmp / "ld", "OGL-00099", info_runner=info, version="v0", environment="dev")

    def test_the_cli_flag_refuses_a_missing_x_drop_record_and_builds_nothing(self) -> None:
        inputs = one_store_inputs(self.tmp, ["21", "X", "Y", "MT"])
        (self.tmp / "in" / "pgen" / "EUR" / "chrX.x-male-het.json").unlink()
        # A Byte Genome and its sidecar, so the host's default (absent on CI) is not what refuses.
        genome = self.tmp / "hg38.bytes"
        genome.touch()
        (self.tmp / "hg38.bytes.json").touch()
        done = TestTheTool.run_tool(self, "build", "--kind", "genotype_store", "--panel", "EUR", "--preflight",
                                    "--chromosomes", "21,X,Y,MT", "--out", str(self.tmp / "out"), "--ld-id", "OGL-00099",
                                    "--ld-root", str(self.tmp / "ld"), "--pgen-root", str(inputs.pgen_root),
                                    "--keep-root", str(inputs.keep_root), "--pcs-root", str(inputs.pcs_root),
                                    "--byte-genome", str(genome))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("chrX.x-male-het.json", done.stderr)
        self.assertFalse((self.tmp / "out").exists())


class TestAnOlderThreeStoreRecordStillReads(unittest.TestCase):
    """Seam 4: a record of a main, Y or MT Store of 0.1.0 or 0.2.0 names no chromosome n, and is valid without one."""

    def document(self, chromosomes: list[str], ploidy: dict, lender: dict | None) -> dict:
        document = TestTheRecordNamesChromosomesAndConversions().document(chromosomes, ploidy, lender)
        document["provenance"]["format_version"] = "0.2.0"
        return document

    def test_a_main_y_and_mt_record_is_valid_without_chromosome_n(self) -> None:
        lender = TestTheRecordNamesChromosomesAndConversions.LENDER
        conversion = {"keep_sha256": sha("k"), "samples_sha256": sha("s")}
        for chromosomes, ploidy, borrowed in (
            ([*map(str, range(1, 23)), "X"], {"chromosomes": ["X"]}, None),
            (["Y"], {"chromosomes": ["Y"], "conversions": {"chrY.pgen": conversion}}, lender),
            (["MT"], {"chromosomes": ["MT"], "conversions": {"chrMT.pgen": conversion}}, lender),
        ):
            with self.subTest(chromosomes=chromosomes[-1]):
                document = self.document(chromosomes, ploidy, borrowed)
                self.assertNotIn("chromosome_n", document["provenance"])
                found = [str(e) for e in record.validate(document, Path("record.yaml"))
                         if e.field.startswith(("chromosomes", "provenance.chromosome_n", "provenance.pc_check_from"))]
                self.assertEqual(found, [])

    def test_the_writer_gives_an_older_info_no_chromosome_n(self) -> None:
        from ld_registry.provenance import record_provenance
        from test_ld_stores import genotype_info

        self.assertNotIn("chromosome_n", record_provenance(genotype_info()))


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
                done = self.run_tool("build", "--kind", "genotype_store", "--panel", "EUR",
                                     "--out", str(self.tmp / "o"), "--ld-id", "OGL-00099", "--byte-genome", str(genome))
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(f"missing Byte Genome", done.stderr)
                self.assertIn(str(missing), done.stderr)
                genome.touch()

    def test_store_is_refused_saying_the_store_is_now_one(self) -> None:
        for kind in ("genotype_store", "ld_store"):
            for store in ("main", "Y", "MT"):
                with self.subTest(kind=kind, store=store):
                    done = self.run_tool("build", "--kind", kind, "--store", store, "--panel", "EUR",
                                         "--out", str(self.tmp / "o"), "--ld-id", "OGL-00099")
                    self.assertEqual(done.returncode, 1, done.stderr)
                    self.assertIn(f"--store {store}", done.stderr)
                    self.assertIn("now one per ancestry", done.stderr)
                    self.assertFalse((self.tmp / "o").exists())

    def test_y_with_a_keep_that_is_not_its_conversions_is_refused_before_the_engine_runs(self) -> None:
        inputs = one_store_inputs(self.tmp, ["22", "Y"])
        (self.tmp / "in" / "pgen" / "EUR" / "chrY.conversion.json").write_text(
            json.dumps({"provenance": {"keep_sha256": sha("else")}}))
        # A Byte Genome and its sidecar, so the host's default (absent on CI) is not what refuses.
        genome = self.tmp / "hg38.bytes"
        genome.touch()
        (self.tmp / "hg38.bytes.json").touch()
        done = self.run_tool("build", "--kind", "genotype_store", "--chromosomes", "22,Y", "--panel", "EUR",
                             "--out", str(self.tmp / "o"), "--ld-id", "OGL-00099", "--ld-root", str(self.tmp / "ld"), "--pgen-root", str(inputs.pgen_root),
                             "--keep-root", str(inputs.keep_root), "--pcs-root", str(inputs.pcs_root),
                             "--byte-genome", str(genome))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("chrY.conversion.json", done.stderr)
        self.assertFalse((self.tmp / "o").exists())


if __name__ == "__main__":
    unittest.main()
