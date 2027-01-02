#!/usr/bin/env python3
"""A study's GRCh37 files of one variant list, lifted once (``manifest_generation.shared_variants``)."""

from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from manifest_generation import shared_variants
from manifest_generation.acquisition_manifest import Lineage, lifted_lineage
from manifest_generation.candidate_workflow import analysis_panel_fill
from manifest_generation.providers.besd.indel_references import NoIndelSettled, Resources
from manifest_generation.shared_variants import Shared, SharedVariantError, apply_all, apply_file, orient, turned
from manifest_generation.source_inventory import sha256_file
from ogstores.bundle import lift_errors

import pyarrow as pa  # after numpy, whose C++ library it then shares

HEADER = "variant_id\tchromosome\tbase_pair_location\teffect_allele\tother_allele\tbeta\tstandard_error\tlog(P)\tp_value\n"
#: GRCh37 contig 1, from position 1.
SEQUENCE = "ACGTCAGGTT"
#: Effect allele, other allele, by row: ALT first; REF first; neither; a settled and an unsettled indel.
VARIANTS = [("1", 2, "t", "c"), ("1", 1, "a", "g"), ("1", 3, "t", "a"), ("1", 5, "ca", "c"), ("1", 7, "g", "gg")]


def packed(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as out:
        out.write(text)
    return path


def unpacked(path: Path) -> list[list[str]]:
    with gzip.open(path, "rt", encoding="utf-8") as lines:
        return [line.rstrip("\n").split("\t") for line in lines]


class SharedVariantsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.source = self.study("GCST1", ["0.10", "-0.20", "0.3", "0.0000", "0.5"])
        fasta = self.tmp / "grch37.fa"
        fasta.write_text(f">1\n{SEQUENCE}\n")
        Path(f"{fasta}.fai").write_text(f"1\t{len(SEQUENCE)}\t3\t{len(SEQUENCE)}\t{len(SEQUENCE) + 1}\n")
        self.resources = Resources(fasta, self.tmp, self.tmp, self.tmp, self.tmp)
        self.shared = self.tmp / "shared"

    def study(self, name: str, betas: list[str], variants=VARIANTS) -> Path:
        return packed(self.tmp / "originals" / f"{name}_GRCh37.tsv.gz", HEADER + "".join(
            f"NA\t{c}\t{p}\t{e}\t{o}\t{beta}\t0.0{number}\t-1\t1e-{number}\n"
            for number, ((c, p, e, o), beta) in enumerate(zip(variants, betas), start=1)))

    def settle(self, prefix: Path, out: Path, resources: Resources, *, workers: int = 1) -> dict[str, int]:
        """``indel_references.write_table`` as it settles row 4 (REF is CA) and not row 5."""
        self.esi = Path(f"{prefix}.esi").read_text()
        packed(out, "chromosome\tposition\tref\talt\tsnp_id\tcpra\tdecided_by\n1\t5\tCA\tC\tx\t1:105:CA:C\tcommon_variant\n")
        return {"common_variant": 1}

    def oriented(self) -> dict:
        with mock.patch.object(shared_variants, "write_table", self.settle):
            return orient(self.source, self.shared, self.resources)

    def prepared(self, chain_sha256: str = "c" * 64, *, fourth=("1", "105", "C", "CA")) -> Shared:
        """The list oriented, then lifted and filled as the two middle steps would: row 2's alleles swap on GRCh38."""
        (self.shared / "shared.orient.json").unlink(missing_ok=True)
        record = self.oriented()
        header = ["chromosome", "base_pair_location", "effect_allele", "other_allele", "beta", "standard_error",
                  "effect_allele_frequency", "p_value", "rsid", "hm_code", "grch37_variant", "frequency_source"]
        filled = packed(self.shared / "filled" / "shared.h.tsv.gz", "\n".join("\t".join(row) for row in [
            header,
            ["1", "101", "A", "G", "1", "1", "0.4", "2", "NA", "11", "1:1:A:G", "P"],
            [*fourth, "-1", "1", "NA", "4", "NA", "10", "1:5:CA:C", "NA"],
            ["1", "102", "T", "C", "1", "1", "0.25", "1", "NA", "10", "1:2:C:T", "P"],
        ]) + "\n")
        (self.shared / "lifted").mkdir(exist_ok=True)
        lift = {"converter_version": 1, "tools": "bcftools", "grch37_sha256": "a" * 64, "grch38_sha256": "b" * 64,
                "chain_sha256": chain_sha256, "source_sha256": record["output_sha256"], "output_sha256": "d" * 64,
                "lost_by_reason": {}}
        (self.shared / "lifted" / "shared.conversion.json").write_text(json.dumps(lift))
        (self.shared / "filled" / "shared.frequency.json").write_text(json.dumps({
            "source_sha256": "d" * 64, "output_sha256": sha256_file(filled), "panel_id": "OGL-00007",
            "panel_sha256": "e" * 64}))
        return Shared(self.shared)

    def test_orient_reads_a_snv_from_the_sequence_and_leaves_out_an_indel_nothing_settles(self) -> None:
        record = self.oriented()
        self.assertEqual(unpacked(self.shared / "shared.tsv.gz"), [
            ["chromosome", "base_pair_location", "effect_allele", "other_allele", "beta", "standard_error", "p_value"],
            ["1", "2", "T", "C", "1", "1", "1"],   # effect allele is ALT
            ["1", "1", "G", "A", "-1", "1", "2"],  # effect allele is REF: turned
            ["1", "5", "C", "CA", "-1", "1", "4"],  # the indel, by the table, though C fits too
        ])
        self.assertEqual((record["rows_read"], record["left_out"]),
                         (5, {"indel_reference_unsettled": 1, "neither_allele_is_grch37_reference": 1}))
        self.assertEqual(self.esi.splitlines(), ["1\t1:5:CA:C\t0\t5\tCA\tC\tnan", "1\t1:7:G:GG\t0\t7\tG\tGG\tnan"])

    def test_a_file_with_its_own_frequency_is_not_for_this_tool(self) -> None:
        source = packed(self.tmp / "own.tsv.gz", HEADER.replace("variant_id", "effect_allele_frequency") + "")
        with self.assertRaisesRegex(SharedVariantError, "effect_allele_frequency"):
            orient(source, self.shared, self.resources)

    def test_each_file_s_effects_are_put_on_the_lifted_variants(self) -> None:
        shared, out = self.prepared(), self.tmp / "out"
        out.mkdir()
        other = self.study("GCST2", ["-1e-5", "+0.7", "9", "-3.0", "9"])
        rows = {}
        for source in (self.source, other):
            apply_file(source, out, shared)
            rows[source.name[:5]] = [row[:8] for row in unpacked(out / f"{source.name[:-7]}.h.tsv.gz")[1:]]
        # Beta turns where the shared row's did: row 2 was turned in orient and back by the lift.
        self.assertEqual(rows["GCST1"], [
            ["1", "101", "A", "G", "-0.20", "0.02", "0.4", "1e-2"],
            ["1", "105", "C", "CA", "0.0000", "0.04", "NA", "1e-4"],
            ["1", "102", "T", "C", "0.10", "0.01", "0.25", "1e-1"],
        ])
        self.assertEqual([row[4] for row in rows["GCST2"]], ["+0.7", "3.0", "-1e-5"])

    def test_the_receipt_is_a_conversion_receipt_that_names_the_panel(self) -> None:
        out = self.tmp / "out"
        self.assertEqual((self.prepared(), apply_all([self.source], self.shared, out))[1], 0)
        receipt = out / "GCST1_GRCh37.conversion.json"
        record = json.loads(receipt.read_text())
        self.assertEqual((record["rows_read"], record["rows_written"], record["rows_lost"]), (5, 3, 2))
        lineage = lifted_lineage(receipt, acquired_sha256=sha256_file(out / "GCST1_GRCh37.h.tsv.gz"))
        lift = json.loads(lineage["lift"])
        self.assertEqual(lineage["original_sha256"], sha256_file(self.source))
        self.assertEqual(lift["panel_frequency"], {"panel_id": "OGL-00007", "panel_sha256": "e" * 64})
        self.assertEqual(lift_errors({**lift, "panel_frequency": {"panel_id": ""}})[0][:15], "panel_frequency")
        self.assertTrue(apply_file(self.source, out, Shared(self.shared))["skipped"])

    def test_rows_that_reach_one_variant_are_both_left_out(self) -> None:
        self.prepared(fourth=("1", "102", "T", "C"))  # where row 1 went
        out = self.tmp / "out"
        self.assertEqual(apply_all([self.source], self.shared, out), 0)
        self.assertEqual([row[:5] for row in unpacked(out / "GCST1_GRCh37.h.tsv.gz")[1:]],
                         [["1", "101", "A", "G", "-0.20"]])
        record = json.loads((out / "GCST1_GRCh37.conversion.json").read_text())
        self.assertEqual((record["rows_written"], record["rows_lost"], record["lost_by_reason"]["lifts_onto_another_row_s_variant"]),
                         (1, 4, 2))
        self.assertEqual(sum(record["lost_by_reason"].values()), 4)

    def test_a_later_file_with_its_own_frequency_is_refused(self) -> None:
        self.prepared()
        for column in ("effect_allele_frequency", "\ufeffeffect_allele_frequency", "all_meta_AF", "n"):
            with self.subTest(column):
                source = self.study("GCST2", ["1"] * 5)
                packed(source, gzip.decompress(source.read_bytes()).decode().replace("variant_id", column))
                self.assertEqual(apply_all([source], self.shared, self.tmp / "out"), 1)
                self.assertEqual(list((self.tmp / "out").iterdir()), [])

    def test_a_variant_the_source_lists_twice_is_kept_and_a_list_with_nothing_left_refused(self) -> None:
        row = {"chromosome": "1", "base_pair_location": "5", "effect_allele": "A", "other_allele": "G"}
        def once(*origins: str) -> list[bool]:
            columns = {name: pa.array([value] * len(origins)) for name, value in row.items()}
            return shared_variants._reached_once({**columns, "grch37_variant": pa.array(origins)}).to_pylist()
        self.assertEqual(once("1:4:G:A", "1:4:G:A"), [True, True])
        self.assertEqual(once("1:4:G:A", "1:4:G:A", "1:9:G:A"), [False] * 3)
        with mock.patch.object(shared_variants, "_reached_once", lambda c: pa.array([False] * len(c["beta"]))):
            with self.assertRaisesRegex(SharedVariantError, "no row is left"):
                self.prepared()

    def test_a_resume_redoes_a_damaged_file_and_one_of_another_chain(self) -> None:
        shared, out = self.prepared(), self.tmp / "out"
        out.mkdir()
        table = out / "GCST1_GRCh37.h.tsv.gz"
        good = apply_file(self.source, out, shared)["output_sha256"]
        table.write_bytes(bytes(table.stat().st_size))
        self.assertNotIn("skipped", apply_file(self.source, out, shared))
        self.assertEqual(sha256_file(table), good)
        receipt = out / "GCST1_GRCh37.conversion.json"
        record = json.loads(receipt.read_text())
        for field in ("output_bytes", "rows_read"):
            receipt.write_text(json.dumps({key: value for key, value in record.items() if key != field}))
            self.assertNotIn("skipped", apply_file(self.source, out, shared))
        other = apply_file(self.source, out, self.prepared("9" * 64))
        self.assertNotIn("skipped", other)
        self.assertEqual(other["chain_sha256"], "9" * 64)

    def test_an_interrupted_orient_is_done_again_and_a_recorded_one_is_not(self) -> None:
        self.oriented()
        with self.assertRaisesRegex(SharedVariantError, "is not rewritten"):
            self.oriented()
        (self.shared / "shared.orient.json").unlink()
        self.assertEqual(self.oriented()["rows_read"], 5)

    def test_a_list_none_of_whose_indels_is_settled_keeps_its_snvs(self) -> None:
        with mock.patch.object(shared_variants, "write_table", side_effect=NoIndelSettled("none")):
            record = orient(self.source, self.shared, self.resources)
        self.assertEqual(record["left_out"]["indel_reference_unsettled"], 2)
        only_n = self.study("GCST3", ["1"] * 2, [("1", 2, "t", "c"), ("1", 5, "a", "an")])
        self.assertEqual(orient(only_n, self.tmp / "n", self.resources)["left_out"], {"indel_reference_unsettled": 1})
        self.assertEqual(len(unpacked(self.shared / "shared.tsv.gz")), 3)

    def test_a_release_reads_the_panel_from_the_lift(self) -> None:
        row = mock.Mock(data_file="/filtered/GCST1.filtered.tsv.gz", sha256="1" * 64, analysis_id="GCST1")
        panel = {"panel_id": "OGL-00007", "panel_sha256": "e" * 64}
        for lift, source in (({"panel_frequency": panel}, "reference_panel"), ({}, None), (None, None)):
            fill = analysis_panel_fill(row, mock.Mock(acquisition_lineage=Lineage("a", "b", "c", lift=lift)))
            self.assertEqual(fill and (fill.eaf_source, fill.fill_gaps), source and (source, False))

    def test_a_file_of_other_variants_is_refused_and_leaves_nothing(self) -> None:
        self.prepared()
        out = self.tmp / "out"
        for name, variants in (
            ("another", [("1", 2, "g", "c"), *VARIANTS[1:]]), ("reordered", [VARIANTS[1], VARIANTS[0], *VARIANTS[2:]]),
            ("shorter", VARIANTS[:4]), ("turned", [("1", 2, "c", "t"), *VARIANTS[1:]]),
        ):
            with self.subTest(name):
                self.assertEqual(apply_all([self.study(name, ["1"] * 5, variants)], self.shared, out), 1)
                self.assertEqual(list(out.iterdir()), [])

    def test_steps_of_different_lists_are_refused(self) -> None:
        self.prepared()
        conversion = self.shared / "lifted" / "shared.conversion.json"
        conversion.write_text(conversion.read_text().replace("d" * 64, "f" * 64))
        with self.assertRaisesRegex(SharedVariantError, "panel frequencies is not of the file"):
            Shared(self.shared)

    def test_a_number_changes_sign_to_its_own_digits(self) -> None:
        cases = {"0.10": "-0.10", "-0.10": "0.10", "+2": "-2", "0": "0", "-0.00": "-0.00", "NA": "NA",
                 "1e-05": "-1e-05", "-1.5E+3": "1.5E+3", "": "", "0e5": "0e5"}
        every = pa.array([True] * len(cases))
        self.assertEqual(turned(pa.array(list(cases)), every).to_pylist(), list(cases.values()))
        self.assertEqual(turned(pa.array(["inf", "1", "1"]), pa.array([False, True, False])).to_pylist(),
                         ["inf", "-1", "1"])
        for odd in (" 0.25", "-0.25 ", "inf", "-inf", "+-1", "1.2.3"):
            with self.subTest(odd), self.assertRaisesRegex(SharedVariantError, "cannot be turned"):
                turned(pa.array(["0.1", odd]), pa.array([True, True]))


if __name__ == "__main__":
    unittest.main()
