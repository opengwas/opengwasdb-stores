#!/usr/bin/env python3
"""INTERVAL's published tables -> a BESD file set (``providers.besd.interval_values``)."""

from __future__ import annotations

import gzip
import tempfile
import unittest
from pathlib import Path

import numpy as np
import yaml

from manifest_generation.providers.besd.acquire import ChromosomeBesd
from manifest_generation.providers.besd.interval_values import SUFFIXES, IntervalValuesError, main, write

HEADER = ["phenotype_id", "variant_id", "tss_distance", "af", "ma_samples", "ma_count", "pval_nominal", "slope", "slope_se",
          "chr", "pos_b38", "effect_allele", "other_allele", "", "pos_b37", ""]


def row(gene, position, effect, other, slope, se, af="0.9", tss=1000, chromosome="1", distance=None, rsid="rs1"):
    distance = position - tss if distance is None else distance
    return [gene, rsid, str(distance), af, "5", "5", "0", str(slope), str(se), chromosome, str(position), effect, other, "", "1", ""]


class IntervalValues(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name)
        self.out = self.root / "set"
        self.rows = {
            "1": [row("G2", 16000000, "A", "G", 0.5, 0.01, tss=5000), row("G2", 900, "AC", "A", -0.25, 0.125, af="0.97", tss=5000),
                  row("G1", 900, "AC", "A", 1.5, 0.25, af="0.9700004"), row("G1", 950, "C", "T", 0.5, "NA", af="0.8")],
            "2": [row("G3", 70, "T", "C", -3, 0.5, chromosome="2", tss=60)],
        }
        self.labels = {"G1": "ONE", "G2": "", "G3": "THREE"}

    def run_it(self, **options):
        for chromosome, rows in self.rows.items():
            (self.root / f"chr{chromosome}.tsv").write_text("".join("\t".join(r) + "\n" for r in [HEADER, *rows]))
        summary = self.root / "summary.tsv"
        summary.write_text("phenotype_id\tgene_name\n" + "".join(f"{k}\t{v}\n" for k, v in self.labels.items()))
        return write(str(self.root / "chr{}.tsv"), summary, ["1", "2"], 4732, self.out, **options)

    def refused(self, message):
        with self.assertRaisesRegex(IntervalValuesError, message):
            self.run_it()
        self.assertFalse([path for path in self.root.iterdir() if path.name.startswith((".set", "set"))])

    def held(self):
        """{(probe, SNP name): (beta, SE)} of the file set."""
        part = ChromosomeBesd.open(self.out)
        names = [line.split("\t")[1] for line in Path(f"{self.out}.esi").read_text().splitlines()]
        found = {}
        for number, probe in enumerate(part.probes):
            a, b, c = (int(x) for x in part.offsets[2 * number: 2 * number + 3])
            self.assertEqual(part.rows[a:b].tolist(), part.rows[b:c].tolist())
            self.assertTrue((np.diff(part.rows[a:b].astype("i8")) > 0).all())
            found |= {(probe, names[r]): (float(x), float(y)) for r, x, y in zip(part.rows[a:b], part.values[a:b], part.values[b:c])}
        return found

    def test_every_row_with_an_se_is_held_as_published(self) -> None:
        for workers in (1, 2):
            with self.subTest(workers=workers):
                totals = self.run_it(workers=workers)
                self.assertEqual(self.held(), {
                    ("G1", "1:900_AC_A"): (1.5, 0.25), ("G2", "1:900_AC_A"): (-0.25, 0.125),
                    ("G2", "1:16000000_A_G"): (0.5, float(np.float32(0.01))), ("G3", "2:70_T_C"): (-3.0, 0.5)})
                self.assertEqual((totals["associations"], totals["without_an_se"], totals["published_rows"]), (4, 1, 5))
                for suffix in SUFFIXES:
                    Path(f"{self.out}{suffix}").unlink()

    def test_the_annotations_are_the_studys(self) -> None:
        self.run_it()
        self.assertEqual(Path(f"{self.out}.epi").read_text().splitlines(),
                         ["1\tG1\t0\t1000\tONE\tNA", "1\tG2\t0\t5000\tNA\tNA", "2\tG3\t0\t60\tTHREE\tNA"])
        self.assertEqual(Path(f"{self.out}.esi").read_text().splitlines()[0], "1\t1:900_AC_A\t0\t900\tAC\tA\t0.97")
        with gzip.open(f"{self.out}.indel-declared.tsv.gz", "rt") as lines:
            self.assertEqual(lines.read(), "chromosome\tposition\tref\talt\tstudy_id\n1\t900\tAC\tA\trs1\n")
        record = yaml.safe_load(Path(f"{self.out}.published-values.yaml").read_text())
        self.assertEqual((record["sample_size"], [c["associations"] for c in record["chromosomes"]]), (4732, [3, 1]))

    def test_an_se_that_float32_makes_nothing_of_is_none(self) -> None:
        self.rows["1"] += [row("G1", 999, "C", "T", 1, 1e-60), row("G1", 998, "C", "T", 1, 1e300)]
        self.assertEqual(self.run_it()["without_an_se"], 3)

    def test_an_introns_probe_is_an_analysis_id(self) -> None:
        name = "2:50:70:clu_9_-"
        self.rows["2"][0][0] = name
        self.labels[name] = self.labels.pop("G3")
        self.run_it()
        self.assertEqual(Path(f"{self.out}.epi").read_text().splitlines()[-1], "2\t2_50_70_clu_9_minus\t0\t60\tTHREE\tNA")

    def test_an_indel_and_its_reverse_are_both_left_out(self) -> None:
        self.rows["1"] += [row("G1", 900, "A", "AC", 0.5, 0.25, af="0.6"), row("G1", 999, "C", "T", 1, 1)]
        totals = self.run_it()
        self.assertEqual((totals["of_an_indel_and_its_reverse"], totals["associations"]), (3, 3))
        self.assertNotIn(("G2", "1:900_AC_A"), self.held())

    def test_what_is_not_the_studys_table_is_refused(self) -> None:
        first = self.rows["1"][0]
        for name, change, message in (
            ("chromosome", row("G1", 999, "C", "T", 1, 1, chromosome="3"), "its rows are on chromosome"),
            ("frequency", row("G1", 16000000, "A", "G", 1, 1, af="0.8"), "two frequencies"),
            ("repeat", first, "a variant twice"),
            ("repeat without an SE", row("G1", 950, "C", "T", 1, 1, af="0.8"), "a variant twice"),
            ("frequency out of range", row("G1", 999, "C", "T", 1, 1, af="1.5"), "between 0 and 1"),
            ("two ids", row("G1", 16000000, "A", "G", 1, 1, rsid="rs2"), "two ids"),
            ("slope past float32", row("G1", 999, "C", "T", 1e300, 1), "no slope"),
            ("slope", row("G1", 999, "C", "T", "NA", 1), "no slope"),
            ("allele", row("G1", 999, "C", "N", 1, 1), "ACGT"),
            ("same allele", row("G1", 999, "C", "C", 1, 1), "ACGT"),
            ("place", row("G1", 999, "C", "T", 1, 1, distance=5), "two positions"),
            ("only without an SE", row("G4", 999, "C", "T", 1, "NA"), "no usable row"),
            ("unsummarised", row("G4", 999, "C", "T", 1, 1), "do not name the same phenotypes"),
        ):
            with self.subTest(name):
                self.rows["1"].append(change)
                self.refused(message)
                self.rows["1"].pop()

    def test_every_rows_frequency_is_tested_and_not_only_a_variants_first(self) -> None:
        self.rows["1"] += [row("G1", 999, "C", "T", 1, 1, af="0.9999999"), row("G2", 999, "C", "T", 1, 1, af="1.0", tss=5000)]
        self.refused("between 0 and 1")

    def test_an_allele_spelt_na_is_not_missing(self) -> None:
        self.rows["1"].append(row("G1", 999, "NA", "C", 1, 1))
        self.refused("ACGT")

    def test_an_existing_output_is_kept(self) -> None:
        Path(f"{self.out}.esi").write_text("mine")
        with self.assertRaisesRegex(IntervalValuesError, "not rewritten"):
            self.run_it()
        self.assertEqual(Path(f"{self.out}.esi").read_text(), "mine")

    def test_the_command_reports_a_refusal(self) -> None:
        self.assertEqual(main(["--published-pattern", str(self.root / "no{}.tsv"), "--summary", str(self.root / "none"),
                               "--sample-size", "5", "--out", str(self.out)]), 1)


if __name__ == "__main__":
    unittest.main()
