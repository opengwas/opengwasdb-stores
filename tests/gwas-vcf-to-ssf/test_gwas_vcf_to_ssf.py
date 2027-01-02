#!/usr/bin/env python3
"""The GWAS-VCF converter on a genome small enough to know every answer (ADR 0036).

GRCh37 is A(500) B(200) C(500) D(100). GRCh38 is 50 new bases, A, B reversed, C:
A and C lift forward, B lifts through a reverse-strand chain, D has no chain.
One base of A became the study's ALT in GRCh38 and one became neither allele.
The tests need the bcftools liftover plugin, which only the `gwas-vcf` pixi
environment has: `pixi run -e gwas-vcf test-gwas-vcf-to-ssf`. They skip without it.
"""

from __future__ import annotations

import contextlib
import io
import gzip
import json
import random
import subprocess
import tempfile
import unittest
from pathlib import Path

from manifest_generation import gwas_vcf_to_ssf as converter

try:
    TOOLS = converter.Tools.find()
except (converter.ConversionError, OSError):
    TOOLS = None

COMPLEMENT = str.maketrans("ACGT", "TGCA")
SWAPPED, NEITHER = 100, 200  # 0-based GRCh37 positions in A


def _other(*bases: str) -> str:
    return next(base for base in "ACGT" if base not in bases)


def _genome(root: Path) -> tuple[str, str, converter.References]:
    rng = random.Random(7)
    source = "".join(rng.choice("ACGT") for _ in range(1300))
    # A unique anchor for the deletion, so no left-alignment moves it.
    source = source[:800] + "GATC" + source[804:]
    a = list(source[:500])
    a[SWAPPED] = _other(source[SWAPPED])
    a[NEITHER] = _other(source[NEITHER], _other(source[NEITHER]))
    reversed_b = source[500:700].translate(COMPLEMENT)[::-1]
    target = "".join(rng.choice("ACGT") for _ in range(50)) + "".join(a) + reversed_b + source[700:1200]
    for name, contig, sequence in (("37.fa", "1", source), ("38.fa", "chr1", target)):
        (root / name).write_text(f">{contig}\n{sequence}\n")
        size = len(sequence)
        (root / f"{name}.fai").write_text(f"{contig}\t{size}\t{len(contig) + 2}\t{size}\t{size + 1}\n")
    with gzip.open(root / "chain.gz", "wt") as chain:
        chain.write("chain 1000 chr1 1300 + 0 1200 chr1 1250 + 50 1250 1\n500\t200\t200\n500\n\n")
        chain.write("chain 500 chr1 1300 + 500 700 chr1 1250 - 500 700 2\n200\n\n")
    return source, target, converter.References.load(root / "37.fa", root / "38.fa", root / "chain.gz")


def _vcf(path: Path, rows: list[tuple]) -> Path:
    header = ["##fileformat=VCFv4.2", "##contig=<ID=1>",
              "\t".join("#CHROM POS ID REF ALT QUAL FILTER INFO FORMAT x".split())]
    body = ["\t".join(map(str, (*row[:5], ".", "PASS", ".", *row[5:]))) for row in rows]
    text = "\n".join([*header, *body]) + "\n"
    path.write_bytes(subprocess.run([TOOLS.bgzip, "-c"], input=text.encode(), capture_output=True, check=True).stdout)
    return path


def _row(source: str, index: int, name: str, fmt: str, cell: str, alt: str | None = None) -> tuple:
    return ("1", index + 1, name, source[index], alt or _other(source[index]), fmt, cell)


def _read(path: Path) -> list[dict[str, str]]:
    with gzip.open(path, "rt") as handle:
        names = handle.readline().rstrip("\n").split("\t")
        return [dict(zip(names, line.rstrip("\n").split("\t"))) for line in handle]


def _ssf(path: Path, rows: list[tuple], columns: str = "", ending: str = "\n") -> Path:
    """A plain GRCh37 GWAS-SSF table, `other_allele` first of the two so a row reads REF, ALT."""
    names = (columns or SSF).split()
    text = ending.join(["\t".join(names), *("\t".join(map(str, row)) for row in rows)]) + ending
    packed = [TOOLS.bgzip, "-c"] if path.suffix == ".gz" else ["cat"]
    path.write_bytes(subprocess.run(packed, input=text.encode(), capture_output=True, check=True).stdout)
    return path


FULL = "ES:SE:LP:AF:SS:ID"
SSF = "chromosome base_pair_location other_allele effect_allele beta standard_error effect_allele_frequency p_value rsid n"


@unittest.skipUnless(TOOLS, "no bcftools liftover plugin")
class GwasVcfToSsf(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory(prefix="gwas-vcf-to-ssf-")
        cls.addClassCleanup(directory.cleanup)
        cls.out = Path(directory.name) / "out"
        cls.out.mkdir()
        cls.source, cls.target, cls.references = _genome(Path(directory.name))
        source = cls.source
        cls.vcf = _vcf(cls.out / "ieu-x-1.vcf.gz", [
            _row(source, 10, "rs1", FULL, "0.1234567891:0.0200000001:2:0.25:1000001:rs1"),
            _row(source, SWAPPED, "rs2", FULL, "-0.5:0.1:inf:0.0300:500:rs2"),
            _row(source, NEITHER, "rs3", FULL, "0.5:0.1:1:0.1:500:rs3"),
            _row(source, 600, "rs4", "ES:SE:LP:SS", "0.2:0.1:350.5:500"),
            ("1", 801, "rs5", "GATC", "G", FULL, "0.3:0.1:0.5:4e-05:500:rs5"),
            _row(source, 1250, "rs6", FULL, "0.1:0.1:1:0.1:500:rs6"),
            ("MT", 5, "rs7", "A", "C", FULL, "0.1:0.1:1:0.1:500:rs7"),
        ])
        cls.record = converter.convert(cls.vcf, cls.out, cls.references, TOOLS, max_lost=1.0)
        cls.rows = {row["rsid"]: row for row in _read(cls.out / "ieu-x-1.h.tsv.gz")}

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="gwas-vcf-to-ssf-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)

    def refused(self, vcf: Path, message: str) -> None:
        """The file is refused for ``message``, and nothing is left of it."""
        out = self.tmp / "refused"
        out.mkdir(exist_ok=True)
        with self.assertRaisesRegex(converter.ConversionError, message):
            converter.convert(vcf, out, self.references, TOOLS)
        self.assertEqual(list(out.iterdir()), [])

    def test_a_statistic_keeps_the_text_its_source_wrote(self) -> None:
        """Ten digits and an N of 1000001 survive: htslib's 32-bit float keeps neither."""
        row = self.rows["rs1"]
        self.assertEqual((row["beta"], row["standard_error"], row["n"]),
                         ("0.1234567891", "0.0200000001", "1000001"))
        self.assertEqual((row["base_pair_location"], row["hm_code"], row["p_value"]), ("61", "10", "0.01"))

    def test_a_swapped_reference_negates_the_effect_and_complements_the_frequency(self) -> None:
        row = self.rows["rs2"]
        self.assertEqual((row["other_allele"], row["effect_allele"]),
                         (self.target[SWAPPED + 50], self.source[SWAPPED]))
        self.assertEqual((row["beta"], row["effect_allele_frequency"], row["hm_code"]), ("0.5", "0.9700", "11"))
        self.assertEqual(row["p_value"], "0")  # LP=inf

    def test_a_reverse_strand_block_complements_the_alleles_and_keeps_the_effect(self) -> None:
        row = self.rows["rs4"]
        position = int(row["base_pair_location"])
        self.assertEqual(position, 550 + (700 - 600))
        self.assertEqual(row["other_allele"], self.source[600].translate(COMPLEMENT))
        self.assertEqual(row["other_allele"], self.target[position - 1])
        self.assertEqual((row["beta"], row["effect_allele_frequency"]), ("0.2", "NA"))
        self.assertEqual(row["p_value"], "3.16228e-351")  # below the smallest double

    def test_a_deletion_keeps_its_reference_allele(self) -> None:
        row = self.rows["rs5"]
        self.assertEqual((row["other_allele"], row["effect_allele"], row["base_pair_location"]), ("GATC", "G", "851"))
        self.assertEqual(row["effect_allele_frequency"], "4e-05")

    def test_every_row_is_written_or_listed_as_lost_with_a_reason(self) -> None:
        lost = {row["rsid"]: row["reason"] for row in _read(self.out / "ieu-x-1.lost.tsv.gz")}
        self.assertEqual(lost, {"rs3": converter.NEITHER_REFERENCE, "rs6": "UnmappedAnchors",
                                "rs7": converter.NOT_LIFTED_CONTIG})
        counts = [self.record[key] for key in ("rows_read", "rows_written", "rows_lost")]
        self.assertEqual(counts, [7, 4, 3])
        self.assertEqual(json.loads((self.out / "ieu-x-1.conversion.json").read_text()), self.record)

    def test_rows_are_in_position_order_and_absent_columns_are_not_invented(self) -> None:
        positions = [int(row["base_pair_location"]) for row in self.rows.values()]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("n", self.rows["rs1"])
        self.assertFalse({"info", "n_cases"} & set(self.rows["rs1"]))

    def test_a_converted_file_is_not_converted_again(self) -> None:
        again = converter.convert(self.vcf, self.out, self.references, TOOLS, max_lost=1.0)
        self.assertTrue(again["skipped"])

    def test_a_file_it_cannot_read_faithfully_is_refused(self) -> None:
        for rows, message in (
            ([("1", 11, "rs1", "A", "C", "EZ:LP", "2.1:1")], "z-score"),
            ([("1", 11, "rs1", "A", "C,G", "ES:SE", "1:1")], "more than one ALT"),
            ([], "no variants"),
        ):
            with self.subTest(message):
                self.refused(_vcf(self.tmp / "bad.vcf.gz", rows), message)

    def test_a_file_losing_too_many_rows_is_refused(self) -> None:
        self.refused(_vcf(self.tmp / "lossy.vcf.gz", [
            _row(self.source, 10, "rs1", "ES:SE", "1:1"), _row(self.source, 1250, "rs2", "ES:SE", "1:1"),
        ]), "1 of 2 rows have no GRCh38 identity")

    def test_a_truncated_file_is_refused(self) -> None:
        whole = _vcf(self.tmp / "whole.vcf.gz", [
            _row(self.source, index, f"rs{index}", "ES:SE", f"0.{index}:1") for index in range(10, 90)])
        cut = self.tmp / "cut.vcf.gz"
        cut.write_bytes(whole.read_bytes()[:-60])
        self.refused(cut, "bgzip")


@unittest.skipUnless(TOOLS, "no bcftools liftover plugin")
class PlainSsfToGrch38(unittest.TestCase):
    """The authors' own GRCh37 GWAS-SSF, whose `other_allele` is the reference on all but a few rows."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="gwas-ssf-to-grch38-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.source, self.target, self.references = _genome(self.tmp)

    def row(self, index: int, name: str, *, turned: bool = False, p: str = "0.01") -> tuple:
        ref, alt = self.source[index], _other(self.source[index], self.target[index + 50])
        alleles = (alt, ref) if turned else (ref, alt)
        return ("1", index + 1, *alleles, "0.5", "0.1", "0.0300", p, name, "500")

    def convert(self, rows: list[tuple], columns: str = "", *, max_lost: float = 1.0, ending: str = "\n",
                max_coded: float = 0.0, either: bool = False, name: str = "study.tsv.gz") -> dict:
        path = _ssf(self.tmp / name, rows, columns, ending)
        self.record = converter.convert(path, self.out, self.references, TOOLS, max_lost=max_lost,
                                        max_coded=max_coded, either=either)
        self.rows = {row["rsid"]: row for row in _read(self.out / "study.h.tsv.gz")}
        return self.record

    def test_a_row_keeps_its_effect_and_the_p_value_as_written(self) -> None:
        record = self.convert([self.row(10, "rs1", p="1.234567890123e-400"), self.row(20, "rs2", p="NA")])
        row = self.rows["rs1"]
        self.assertEqual((row["base_pair_location"], row["other_allele"], row["beta"], row["p_value"], row["n"]),
                         ("61", self.source[10], "0.5", "1.234567890123e-400", "500"))
        self.assertEqual(self.rows["rs2"]["p_value"], "NA")
        self.assertEqual((record["rows_written"], record["rows_with_effect_on_reference"]), (2, 0))

    def test_an_effect_on_the_reference_is_turned_round(self) -> None:
        record = self.convert([self.row(10, "rs1"), self.row(20, "rs2", turned=True)])
        kept, turned = self.rows["rs1"], self.rows["rs2"]
        self.assertEqual((kept["beta"], kept["effect_allele_frequency"]), ("0.5", "0.0300"))
        self.assertEqual(turned["other_allele"], self.source[20])
        self.assertEqual((turned["beta"], turned["effect_allele_frequency"]), ("-0.5", "0.9700"))
        self.assertEqual(record["rows_with_effect_on_reference"], 1)

    def test_turned_here_and_swapped_by_the_lift_is_the_effect_as_written(self) -> None:
        other, effect = self.target[SWAPPED + 50], self.source[SWAPPED]
        self.convert([("1", SWAPPED + 1, other, effect, "0.5", "0.1", "0.0300", "0.01", "rs1", "500")])
        row = self.rows["rs1"]
        self.assertEqual((row["other_allele"], row["effect_allele"], row["beta"], row["effect_allele_frequency"]),
                         (other, effect, "0.5", "0.0300"))

    def test_an_indel_and_a_reverse_strand_block_lift(self) -> None:
        self.convert([
            ("1", 801, "GATC", "G", "0.3", "0.1", "0.1", "0.01", "deletion", "500"), self.row(600, "reversed")])
        deletion = self.rows["deletion"]
        self.assertEqual((deletion["other_allele"], deletion["effect_allele"], deletion["base_pair_location"]),
                         ("GATC", "G", "851"))
        self.assertEqual((self.rows["reversed"]["other_allele"], self.rows["reversed"]["beta"]),
                         (self.source[600].translate(COMPLEMENT), "0.5"))

    def test_a_row_on_neither_reference_is_lost_with_its_reason(self) -> None:
        wrong = _other(self.source[30])
        record = self.convert([self.row(10, "rs1"), (
            "1", 31, wrong, _other(self.source[30], wrong), "0.5", "0.1", "0.1", "0.01", "rs2", "500")])
        self.assertEqual(record["lost_by_reason"], {converter.NEITHER_SOURCE_REFERENCE: 1})
        self.assertEqual(record["rows_read"], record["rows_written"] + record["rows_lost"])

    def test_coded_indels_are_lost_only_where_the_file_may_have_them(self) -> None:
        rows = [self.row(10, "rs1"), ("1", 31, "R", "D", "0.5", "0.1", "0.1", "0.01", "rs2", "500"),
                ("1", 41, "2", "1", "0.5", "0.1", "0.1", "0.01", "rs3", "500")]
        with self.assertRaisesRegex(converter.ConversionError, "not sequences"):
            self.convert(rows)
        record = self.convert(rows, max_lost=0.0, max_coded=0.7)
        self.assertEqual(record["lost_by_reason"], {converter.CODED_ALLELES: 2})
        self.assertEqual(list(self.rows), ["rs1"])
        with self.assertRaisesRegex(converter.ConversionError, "2 of 3 rows name their alleles by code"):
            self.convert(rows, max_coded=0.5)

    def test_a_file_with_nothing_left_to_write_is_refused(self) -> None:
        with self.assertRaisesRegex(converter.ConversionError, "none of the 1 rows could be written"):
            self.convert([("1", 31, "R", "D", "0.5", "0.1", "0.1", "0.01", "rs2", "500")], max_coded=1.0)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_conversion_made_before_that_wrote_nothing_is_refused_too(self) -> None:
        with self.assertRaisesRegex(converter.ConversionError, "none of the 2 rows could be written"):
            converter._hold_to(1.0, 2, 0, 2, {converter.NEITHER_REFERENCE: 1, converter.CODED_ALLELES: 1}, 1.0)

    def test_a_coded_limit_met_exactly_is_allowed_and_one_that_is_no_fraction_is_refused(self) -> None:
        converter._hold_to(0.0, 100, 0, 29, {converter.CODED_ALLELES: 29}, 0.29)
        for limit in ("nan", "inf", "1.1", "-0.1"):
            with self.subTest(limit), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                converter.main(["--out-dir", "o", "--grch37", "a", "--grch38", "b", "--chain", "c",
                                f"--max-coded-alleles={limit}", "x.tsv.gz"])

    def test_an_allele_that_is_no_known_code_is_refused_even_there(self) -> None:
        good = self.row(10, "rs1")
        with self.assertRaisesRegex(converter.ConversionError, "not sequences"):
            self.convert([good, (*good[:3], "<DEL>", *good[4:])], max_coded=1.0)

    def test_a_file_whose_other_allele_is_not_the_reference_is_refused(self) -> None:
        with self.assertRaisesRegex(converter.ConversionError, "effect allele is the GRCh37 reference on 1 of 2"):
            self.convert([self.row(10, "rs1"), self.row(20, "rs2", turned=True)], max_lost=0.01)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_file_with_either_allele_as_the_effect_is_read_where_it_is_said_to_be_one(self) -> None:
        """Every row is turned to the reference; an indel that fits both ways is lost, one that fits one way is not."""
        indel = lambda *alleles, name: ("1", 801, *alleles, "0.3", "0.1", "0.1", "0.01", name, "500")  # noqa: E731
        rows = [self.row(10, "rs1", turned=True), self.row(20, "rs2", turned=True), self.row(30, "rs3"),
                indel("G", "GATC", name="both"), indel("GATC", "G", name="both too"),
                indel("GTTT", "G", name="insertion")]
        with self.assertRaisesRegex(converter.ConversionError, "--effect-either-allele reads such a file"):
            self.convert(rows, max_lost=0.0)
        record = self.convert(rows, max_lost=0.0, either=True)
        self.assertEqual(record["lost_by_reason"], {converter.INDEL_FITS_BOTH_WAYS: 2})
        self.assertEqual({name: row["beta"] for name, row in self.rows.items()},
                         {"rs1": "-0.5", "rs2": "-0.5", "rs3": "0.5", "insertion": "-0.3"})
        self.assertEqual((self.rows["insertion"]["other_allele"], self.rows["insertion"]["effect_allele"]), ("G", "GTTT"))
        self.assertTrue(self.convert(rows, max_lost=0.0, either=True)["skipped"])
        self.assertNotIn("skipped", self.convert(rows, either=False))  # read the other way, it is another conversion
        self.assertEqual(len(self.rows), 6)

    def test_an_unzipped_file_and_blank_alleles_are_read(self) -> None:
        blank = ("1", 31, "", "", "0.5", "0.1", "0.1", "0.01", "rs2", "500")
        with self.assertRaisesRegex(converter.ConversionError, "not sequences"):
            self.convert([self.row(10, "rs1"), blank], name="study.tsv")
        rows = [self.row(10, "rs1"), blank, (*blank[:3], "A", *blank[4:]), (*blank[:2], "NA", "NA", *blank[4:])]
        record = self.convert(rows, name="study.tsv", max_lost=0.0, max_coded=0.75)
        self.assertEqual((record["lost_by_reason"], list(self.rows)), ({converter.CODED_ALLELES: 3}, ["rs1"]))

    def test_a_log_p_column_and_windows_line_ends_are_read(self) -> None:
        self.convert([self.row(10, "rs1", p="350.5")], SSF.replace("p_value", "neg_log_10_p_value"), ending="\r\n")
        self.assertEqual((self.rows["rs1"]["p_value"], self.rows["rs1"]["n"]), ("3.16228e-351", "500"))

    def test_a_capital_n_column_is_the_rows_sample_size(self) -> None:
        self.convert([self.row(10, "rs1")], SSF.removesuffix(" n") + " N")
        self.assertEqual(self.rows["rs1"]["n"], "500")

    def test_a_file_converted_before_is_held_to_the_limit_asked_for_now(self) -> None:
        rows = [self.row(10, "rs1"), self.row(20, "rs2", turned=True)]
        self.convert(rows)
        with self.assertRaisesRegex(converter.ConversionError, "effect allele is the GRCh37 reference on 1 of 2"):
            self.convert(rows, max_lost=0.01)

    def test_a_table_it_cannot_read_faithfully_is_refused(self) -> None:
        good = self.row(10, "rs1")
        for rows, columns, message in (
            ([good], SSF.replace(" n", " hm_code"), "harmonised"),
            ([good], SSF.replace("standard_error", "se"), "no column standard_error"),
            ([good], SSF.replace("p_value", "p"), "no p-value column"),
            ([good], SSF.replace("rsid", "N"), "two sample-size columns"),
            ([good[:-1]], "", "expected 10 columns"),
            ([(*good[:3], "<DEL>", *good[4:])], "", "not sequences"),
        ):
            with self.subTest(message), self.assertRaisesRegex(converter.ConversionError, message):
                self.convert(rows, columns)
            self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
