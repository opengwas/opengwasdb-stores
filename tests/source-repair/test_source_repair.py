"""The repair-source command, through the files and records it writes."""

from __future__ import annotations

import contextlib
import csv
import gzip
import io
import hashlib
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from opengwasdb.stats import MISSING_STATISTICS
from opengwasdb.readers.effect_source import RowCells, resolve_effect_source, row_statistics

from manifest_generation import source_repair

COLUMNS = (
    "chromosome", "base_pair_location", "effect_allele", "other_allele", "beta",
    "standard_error", "ci_lower", "ci_upper", "effect_allele_frequency", "p_value",
    "rsid", "n", "z_score", "odds_ratio", "HetPVal",
)
UNCHANGED = (
    "chromosome", "base_pair_location", "effect_allele", "other_allele",
    "effect_allele_frequency", "p_value", "rsid", "n", "z_score", "odds_ratio", "HetPVal",
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SourceRepair(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def write_source(self, rows: list[dict[str, str]], name="A1.h.tsv.gz") -> Path:
        path = self.dir / name
        with gzip.open(path, "wt", newline="") as handle:
            writer = csv.DictWriter(handle, COLUMNS, delimiter="\t", lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        return path

    def write_review(self, rows) -> Path:
        table = self.dir / "reviewed.tsv"
        with table.open("w", newline="") as handle:
            writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
            writer.writerow(("analysis_id", "source_file", "repair", "n_cases", "n_controls", "source", "reason"))
            writer.writerows(rows)
        return table

    def invoke(self, table: Path, out: Path) -> tuple[int, str]:
        error = io.StringIO()
        with contextlib.redirect_stderr(error), contextlib.redirect_stdout(io.StringIO()):
            code = source_repair.main([str(table), "--out-dir", str(out), "--jobs", "1"])
        return code, error.getvalue()

    def repair(self, source: Path, repair="se_from_p", cases="", controls="") -> tuple[dict, list[dict[str, str]]]:
        table = self.write_review([("A1", source, repair, cases, controls, "PMID 1", "reviewed fault")])
        out = self.dir / f"out-{repair}"
        code, error = self.invoke(table, out)
        self.assertEqual((code, error), (0, ""))
        record = json.loads((out / "A1.repair.json").read_text())
        with gzip.open(out / "A1.h.tsv.gz", "rt", newline="") as handle:
            rows = list(csv.DictReader(handle, delimiter="\t"))
        return record, rows

    def test_per_genotype_sd_scales_by_each_rows_frequency_and_blanks_missing_frequency(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="1000", z_score="9", p_value="1e-20")
        source = self.write_source([
            dict(common, beta="0.46770717334674267", standard_error="0.9354143466934853",
                 ci_lower="0.0", ci_upper="0.9354143466934853", effect_allele_frequency="0.125"),
            dict(common, beta="0.25", standard_error="0.5", ci_lower="-0.25", ci_upper="0.75",
                 effect_allele_frequency="0.5"),
            dict(common, beta="0.25", standard_error="0.5", ci_lower="-0.25", ci_upper="0.75",
                 effect_allele_frequency="1"),
            dict(common, beta="0.25", standard_error="0.5", ci_lower="-0.25", ci_upper="0.75",
                 effect_allele_frequency="NA"),
        ])
        record, rows = self.repair(source, "per_genotype_sd")
        # At p=1/8, sqrt(2p(1-p)) = sqrt(7/32), so these worked values become 1, 2, 0 and 2.
        self.assertAlmostEqual(float(rows[0]["beta"]), 1.0)
        self.assertAlmostEqual(float(rows[0]["standard_error"]), 2.0)
        self.assertAlmostEqual(float(rows[0]["ci_lower"]), 0.0)
        self.assertAlmostEqual(float(rows[0]["ci_upper"]), 2.0)
        self.assertAlmostEqual(float(rows[1]["beta"]), 0.35355339059327373)
        for row in rows[2:]:
            self.assertEqual(tuple(row[column] for column in ("beta", "standard_error", "ci_lower", "ci_upper")),
                             ("", "", "", ""))
        self.assertEqual(record["rows_scaled"], 2)
        self.assertEqual(record["rows_blanked_no_frequency"], 2)
        self.assertEqual(record["rows_written"], 4)

    def reversal_row(self, **cells: str) -> dict[str, str]:
        return {**dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G", rsid="rs1",
                       n="1000", p_value="0.01", effect_allele_frequency="0.3"), **cells}

    def test_reverse_effects_turns_every_effect_and_its_interval_round(self) -> None:
        source = self.write_source([
            self.reversal_row(beta="0.250", standard_error="0.10", ci_lower="0.054", ci_upper="0.446", z_score="2.5"),
            self.reversal_row(beta="-1.5e-3", standard_error="0.10"),
            self.reversal_row(beta="+0.5", standard_error="0.10"),
            self.reversal_row(beta="0", standard_error="0.10"),
            self.reversal_row(beta="NA", standard_error="0.10"),
            self.reversal_row(odds_ratio="1.25", standard_error="0.10", ci_lower="1.0", ci_upper="1.6"),
            # An interval on neither scale of its effect cannot be turned round, so it goes.
            self.reversal_row(beta="0.250", odds_ratio="1.284", standard_error="0.10", ci_lower="1.05", ci_upper="1.56"),
        ])
        record, rows = self.repair(source, "reverse_effects")
        # A beta changes only its sign: the source's digits stay.
        self.assertEqual([row["beta"] for row in rows], ["-0.250", "1.5e-3", "-0.5", "0", "NA", "", "-0.250"])
        self.assertEqual((float(rows[0]["ci_lower"]), float(rows[0]["ci_upper"])), (-0.446, -0.054))
        self.assertAlmostEqual(float(rows[5]["odds_ratio"]), 0.8)
        self.assertAlmostEqual(float(rows[5]["ci_lower"]), 0.625)
        self.assertAlmostEqual(float(rows[5]["ci_upper"]), 1.0)
        self.assertAlmostEqual(float(rows[6]["odds_ratio"]), 1 / 1.284)
        self.assertEqual((rows[6]["ci_lower"], rows[6]["ci_upper"]), ("", ""))
        for row in rows:
            self.assertEqual((row["standard_error"], row["p_value"], row["effect_allele_frequency"]), ("0.10", "0.01", "0.3"))
        self.assertEqual((record["repair"], record["fault"]), ("reverse_effects", "effects_for_the_other_allele"))
        self.assertEqual((record["rows_reversed"], record["intervals_blanked_not_beta_scale"], record["rows_written"]), (5, 1, 7))

    def test_reverse_common_allele_turns_round_only_a_common_stated_allele(self) -> None:
        cells = dict(beta="0.25", standard_error="0.1", odds_ratio="")
        source = self.write_source([
            self.reversal_row(**cells, effect_allele_frequency=frequency)
            for frequency in ("0.1", "0.479", "0.48", "0.5", "0.52", "0.521", "0.9", "NA", "1")
        ])
        record, rows = self.repair(source, "reverse_common_allele")
        # From 0.48 to 0.52 the sample's minor allele is not known, so the effect is dropped.
        self.assertEqual([row["beta"] for row in rows], ["0.25", "0.25", "", "", "", "-0.25", "-0.25", "", ""])
        self.assertEqual([row["standard_error"] for row in rows], ["0.1", "0.1", "", "", "", "0.1", "0.1", "", ""])
        self.assertEqual((record["rows_reversed"], record["rows_blanked_near_half"], record["rows_blanked_no_frequency"]), (2, 3, 2))

    def test_beta_in_odds_ratio_undoes_the_inversion_of_swapped_rows(self) -> None:
        # P is 2 Phi(-|beta/SE|): 0.05 at 1.959964, 0.3173105 at 1. The third row's beta was -0.05 for the
        # other allele, with an interval of -0.246 to 0.146, before harmonisation swapped and inverted it.
        betas = [dict(odds_ratio="0.1959964", standard_error="0.1", p_value="0.05", hm_code="10"),
                 dict(odds_ratio="-0.10", standard_error="0.1", p_value="0.3173105", hm_code="5",
                      ci_lower="-0.296", ci_upper="0.096"),
                 dict(odds_ratio="-20", standard_error="0.1", p_value="0.6170751", hm_code="11",
                      ci_lower=str(1 / 0.146), ci_upper=str(1 / -0.246)),
                 dict(odds_ratio="NA", standard_error="NA", p_value="NA", hm_code="11")]
        columns = [name for name in COLUMNS if name != "beta"] + ["hm_code"]

        def write(rows: list[dict[str, str]], columns=columns) -> Path:
            path = self.dir / "A1.h.tsv.gz"
            with gzip.open(path, "wt", newline="") as handle:
                writer = csv.DictWriter(handle, columns, delimiter="\t", lineterminator="\n", restval="")
                writer.writeheader()
                writer.writerows([self.reversal_row(**row) for row in rows])
            return path

        record, rows = self.repair(write(betas), "beta_in_odds_ratio")
        self.assertNotIn("odds_ratio", rows[0])
        self.assertEqual([row["beta"] for row in rows], ["0.1959964", "-0.10", "0.050000000000000003", "NA"])
        self.assertEqual((rows[1]["ci_lower"], rows[1]["ci_upper"]), ("-0.296", "0.096"))
        self.assertAlmostEqual(float(rows[2]["ci_lower"]), -0.146)
        self.assertAlmostEqual(float(rows[2]["ci_upper"]), 0.246)
        self.assertEqual([row["standard_error"] for row in rows], ["0.1", "0.1", "0.1", "NA"])
        self.assertEqual((record["fault"], record["rows_negative_in_ratio_column"], record["rows_reversed"],
                          record["beta_z_rows"], record["beta_z_share_apart"]),
                         ("beta_in_the_odds_ratio_column", 2, 1, 3, 0.0))
        ratio = dict(odds_ratio="1.05", standard_error="0.1", p_value="0.6256", hm_code="10")
        for rows, names, message in (
            (betas[:1], columns, "no value in odds_ratio is negative"),
            # One row in 21 is a true odds ratio: a median would not see it.
            ([ratio, *betas[:2] * 10], columns, "not betas on the SE's scale"),
            (betas, [*COLUMNS, "hm_code"], "has a beta column already"),
            ([{**row, "hm_code": ""} for row in betas], columns, "has an effect and no hm_code"),
            ([{k: v for k, v in row.items() if k != "hm_code"} for row in betas], columns[:-1], "no hm_code column"),
            ([*betas, dict(ratio, odds_ratio="0", hm_code="11")], columns, "holds 0 for an inverted beta"),
        ):
            with self.subTest(message=message):
                table = self.write_review([("A1", write(rows, names), "beta_in_odds_ratio", "", "", "PMID 1", "reviewed")])
                code, error = self.invoke(table, self.dir / "refused")
                self.assertEqual(code, 2)
                self.assertIn(message, error)
                self.assertFalse((self.dir / "refused/A1.h.tsv.gz").exists())

    def test_blank_chromosome_x_takes_the_effects_from_x_alone(self) -> None:
        cells = dict(odds_ratio="0.05", standard_error="0.04", ci_lower="0.01", ci_upper="0.09")
        source = self.write_source([self.reversal_row(**{**cells, "chromosome": name})
                                    for name in ("1", "X", "23", "chrX", "22", "2")])
        record, rows = self.repair(source, "blank_chromosome_x")
        for row in rows:
            on_x = row["chromosome"] in ("X", "23", "chrX")
            self.assertEqual({name: row[name] for name in cells}, dict.fromkeys(cells, "") if on_x else cells)
            self.assertEqual((row["p_value"], row["effect_allele_frequency"]), ("0.01", "0.3"))
        self.assertEqual((record["fault"], record["rows_blanked_chromosome_x"], record["rows_written"]),
                         ("effects_misfiled_on_chromosome_x", 3, 6))
        autosomes = self.write_source([self.reversal_row(**cells)])
        table = self.write_review([("A1", autosomes, "blank_chromosome_x", "", "", "PMID 1", "reviewed")])
        code, error = self.invoke(table, self.dir / "refused")
        self.assertEqual(code, 2)
        self.assertIn("no chromosome X row to blank", error)

    def write_z_source(self, rows: list[tuple[str, str]], columns=("Zscore", "hm_code")) -> Path:
        path = self.dir / "A1.h.tsv.gz"
        with gzip.open(path, "wt", newline="") as handle:
            handle.write("\t".join(("chromosome", "base_pair_location", "effect_allele", "other_allele", "p_value", "N", *columns)) + "\n")
            handle.writelines("\t".join(("1", "10", "A", "G", "0.01", "1000", *row)) + "\n" for row in rows)
        return path

    def test_reverse_swapped_z_turns_round_only_the_rows_the_harmoniser_swapped(self) -> None:
        codes = ("5", "6", "7", "8", "10", "11", "12", "13", "14", "11.0")
        source = self.write_z_source([("-1.250", code) for code in codes] + [("0.97", "11"), ("NA", "NA")])
        record, rows = self.repair(source, "reverse_swapped_z")
        self.assertEqual([row["Zscore"] for row in rows],
                         ["-1.250", "1.250", "-1.250", "1.250", "-1.250", "1.250", "-1.250", "1.250", "-1.250", "1.250", "-0.97", "NA"])
        self.assertEqual((record["rows_reversed"], record["rows_written"]), (6, 12))

    def test_a_z_repair_refuses_a_file_it_would_not_change_or_cannot_read(self) -> None:
        review = lambda path, repair: self.write_review([("A1", path, repair, "", "", "PMID 1", "reviewed")])
        held_as_beta = self.write_source([self.reversal_row(beta="0.1", standard_error="0.1", z_score="1")], "beta.h.tsv.gz")
        for path, repair, message in (
            (held_as_beta, "reverse_swapped_z", "the engine reads its beta or odds_ratio, not its z-score"),
            (self.write_z_source([("1.5",)], ("Zscore",)), "reverse_swapped_z", "no hm_code column"),
        ):
            with self.subTest(message=message):
                code, error = self.invoke(review(path, repair), self.dir / "out")
                self.assertEqual(code, 2)
                self.assertIn(message, error)
        code, error = self.invoke(review(self.write_z_source([("1.5", "")]), "reverse_swapped_z"), self.dir / "out")
        self.assertEqual(code, 2)
        self.assertIn("line 2 has a z-score and no hm_code", error)
        code, error = self.invoke(review(self.write_z_source([("1.5", "11")]), "reverse_effects"), self.dir / "out")
        self.assertEqual(code, 2)
        self.assertIn("the effect is a z-score", error)

    #: OGS-00032's Z-score files as we hold them: Z in `beta`, SE 1, the unflipped duplicate
    #: `Zscore`, a per-row `n` (#643).
    Z_COLUMNS = ("chromosome", "base_pair_location", "effect_allele", "other_allele", "beta", "standard_error",
                 "effect_allele_frequency", "p_value", "Zscore", "n")

    def write_table(self, columns: tuple[str, ...], rows: list[tuple[str, ...]], name="A1.h.tsv.gz") -> Path:
        path = self.dir / name
        with gzip.open(path, "wt", newline="") as handle:
            handle.write("\t".join(columns) + "\n")
            handle.writelines("\t".join(row) + "\n" for row in rows)
        return path

    @staticmethod
    def p_of(z: float) -> str:
        from scipy import stats

        return repr(float(2 * stats.norm.sf(abs(z))))

    def z_rows(self, cells: list[tuple[str, str, str]], se="1") -> list[tuple[str, ...]]:
        """(z, frequency, n) rows, each with the P its z gives and the duplicate turned round."""
        rows = []
        for z, frequency, n in cells:
            p = self.p_of(float(z)) if z not in ("NA", "") else "0.5"
            rows.append(("1", "10", "A", "G", z, se, frequency, p, z.lstrip("-") if z.startswith("-") else "-" + z, n))
        return rows

    def test_z_to_beta_converts_each_row_by_its_frequency_and_sample_size(self) -> None:
        cells = [("9.22", "0.365", "213154"), ("-1.5", "0.018", "92615"), ("0", "0.5", "120539"),
                 ("2.0", "NA", "92615"), ("2.0", "1", "92615"), ("-3.0", "0.2", "0"), ("2.5", "0.2", "NA"),
                 ("NA", "0.2", "92615")]
        source = self.write_table(self.Z_COLUMNS, self.z_rows(cells))
        record, rows = self.repair(source, "z_to_beta")
        from opengwasdb.readers.effect_source import derive_z_score_effect

        for (z, frequency, n), row in zip(cells[:3], rows):
            # The independent calculation is the engine's own, for a signed z beside a frequency and N.
            beta, se = derive_z_score_effect(float(z), float(frequency), float(n))
            self.assertEqual((float(row["beta"]), float(row["standard_error"])), (beta, se))
            statistics = row_statistics(resolve_effect_source(self.Z_COLUMNS), RowCells(
                effect=float(row["beta"]), standard_error=float(row["standard_error"]), p_value=float(row["p_value"])))
            self.assertEqual((statistics.beta, statistics.se, statistics.se_from_p_value), (beta, se, False))
        # ALB rs11552708-A, the review's worked check: 0.029, SE 0.0032.
        self.assertAlmostEqual(float(rows[0]["beta"]), 0.029, places=3)
        # No usable frequency, n or z: blanked and counted, never guessed. A z-less row's SE of 1 is no
        # precision, and the engine would read it as one.
        self.assertEqual([(row["beta"], row["standard_error"]) for row in rows[3:]], [("", "")] * 5)
        for row, source_row in zip(rows, self.z_rows(cells)):
            self.assertEqual((row["p_value"], row["Zscore"], row["n"]), (source_row[7], source_row[8], source_row[9]))
        self.assertEqual((record["repair"], record["fault"]), ("z_to_beta", "effect_is_a_z_score"))
        self.assertEqual((record["rows_scaled"], record["rows_blanked_no_frequency"],
                          record["rows_blanked_no_sample_size"], record["rows_blanked_no_z"],
                          record["rows_kept_unusable"]), (3, 2, 2, 1, 0))
        self.assertEqual((record["z_form"], record["z_p_rows_compared"], record["z_p_rows_disagree"]),
                         ("beta_with_se_1", 7, 0))

    def test_z_to_beta_reads_the_catalogs_corrected_copy_too(self) -> None:
        columns = ("chromosome", "base_pair_location", "effect_allele", "other_allele", "z-score",
                   "standard_error", "effect_allele_frequency", "p_value", "n")
        # The Catalog writes #NA in every SE cell; it is read as missing without a cell parsed in Python.
        rows = [row[:8] + row[9:] for row in self.z_rows([("9.22", "0.365", "213154"), ("-1.5", "0.018", "92615")],
                                                          se="#NA")]
        with unittest.mock.patch.object(source_repair, "_float", side_effect=AssertionError("parsed in Python")):
            record, repaired = self.repair(self.write_table(columns, rows), "z_to_beta")
        from opengwasdb.readers.effect_source import derive_z_score_effect

        # The z-score column becomes the beta the engine reads; nothing else in the header changes.
        self.assertEqual(list(repaired[0]), ["beta" if c == "z-score" else c for c in columns])
        for (z, frequency, n), row in zip((("9.22", "0.365", "213154"), ("-1.5", "0.018", "92615")), repaired):
            self.assertEqual((float(row["beta"]), float(row["standard_error"])),
                             derive_z_score_effect(float(z), float(frequency), float(n)))
        self.assertEqual((record["z_form"], record["rows_scaled"]), ("z_score_with_se_blank", 2))

    def test_z_to_beta_refuses_a_file_that_is_not_a_z_score_file(self) -> None:
        review = lambda path: self.write_review([("A1", path, "z_to_beta", "", "", "PMID 1", "reviewed")])
        good = [("2.0", "0.2", "1000"), ("-3.0", "0.3", "1000"), ("1.0", "0.4", "1000")]
        wrong_p = self.z_rows(good)
        wrong_p[1] = wrong_p[1][:7] + ("0.5",) + wrong_p[1][8:]
        corrected = ("chromosome", "base_pair_location", "effect_allele", "other_allele", "z_score",
                     "standard_error", "effect_allele_frequency", "p_value", "n")
        for name, path, message in (
            ("se", self.write_table(self.Z_COLUMNS, self.z_rows(good[:2]) + self.z_rows(good[2:], se="0.5"), "se.h.tsv.gz"),
             "line 4: a z-score file's SE is 1 on every row"),
            ("p", self.write_table(self.Z_COLUMNS, wrong_p, "p.h.tsv.gz"), "1 of 3 rows"),
            ("corrected-se", self.write_table(corrected, [r[:8] + r[9:] for r in self.z_rows(good)], "c.h.tsv.gz"),
             "line 2: the corrected copy's SE is blank on every row"),
            # Not finite is not missing: an infinite SE is a value, which the engine would refuse or read.
            ("corrected-inf", self.write_table(corrected, [r[:8] + r[9:] for r in self.z_rows(good[:1], se="#NA")]
                                               + [r[:8] + r[9:] for r in self.z_rows(good[1:], se="Inf")], "ci.h.tsv.gz"),
             "line 3: the corrected copy's SE is blank on every row"),
            ("no-n", self.write_table(self.Z_COLUMNS[:-1], [r[:-1] for r in self.z_rows(good)], "n.h.tsv.gz"),
             "no per-row n column"),
        ):
            with self.subTest(name=name):
                code, error = self.invoke(review(path), self.dir / f"out-{name}")
                self.assertEqual(code, 2)
                self.assertIn(message, error)
        # The few rows whose |z| and P disagree in a real file pass under the tolerance.
        with unittest.mock.patch.object(source_repair, "Z_P_TOLERANCE", 0.5):
            code, error = self.invoke(review(self.write_table(self.Z_COLUMNS, wrong_p, "p2.h.tsv.gz")), self.dir / "out-ok")
        self.assertEqual((code, error), (0, ""))
        record = json.loads((self.dir / "out-ok" / "A1.repair.json").read_text())
        self.assertEqual((record["z_p_rows_disagree"], record["z_p_rows_compared"]), (1, 3))
        # |-3| against the z of P = 0.5, 0.674.
        self.assertAlmostEqual(record["z_p_max_difference"], 3 - 0.6744897501960817)

    def or_rows(self, betas: list[str], se="0.011") -> list[dict[str, str]]:
        return [self.reversal_row(beta=beta, standard_error=se, odds_ratio="", p_value="0.01") for beta in betas]

    def test_or_to_log_or_logs_the_odds_ratio_the_harmonised_beta_holds(self) -> None:
        betas = ["0.985", "-0.924", "1.018", "-1.05", "0", "NA"]
        record, rows = self.repair(self.write_source(self.or_rows(betas)), "or_to_log_or")
        # rs11584700: G harmonised to -0.924, so OR(G) = 1/0.924 and log OR(G) = +0.079 (A: -0.079).
        expected = [math.log(0.985), -math.log(0.924), math.log(1.018), -math.log(1.05)]
        for row, value in zip(rows, expected):
            self.assertAlmostEqual(float(row["beta"]), value, places=15)
        self.assertAlmostEqual(float(rows[1]["beta"]), 0.079, places=3)
        self.assertEqual([row["standard_error"] for row in rows], ["0.011"] * 4 + ["", "0.011"])
        self.assertEqual(rows[4]["beta"], "")
        self.assertEqual(rows[5]["beta"], "NA")
        statistics = row_statistics(resolve_effect_source(COLUMNS), RowCells(
            effect=float(rows[1]["beta"]), standard_error=float(rows[1]["standard_error"])))
        self.assertEqual((statistics.beta, statistics.se), (float(rows[1]["beta"]), 0.011))
        self.assertEqual((record["repair"], record["fault"]), ("or_to_log_or", "odds_ratio_written_as_beta"))
        self.assertEqual((record["rows_scaled"], record["rows_blanked_zero_ratio"], record["rows_kept_unusable"]),
                         (4, 1, 1))
        self.assertAlmostEqual(record["median_abs_beta"], (0.985 + 1.018) / 2)

    def test_or_to_log_or_refuses_a_file_whose_effects_are_not_odds_ratios(self) -> None:
        review = lambda path: self.write_review([("A1", path, "or_to_log_or", "", "", "PMID 1", "reviewed")])
        both = [self.reversal_row(beta="0.98", odds_ratio="0.98", standard_error="0.01")]
        for name, path, message in (
            ("log-scale", self.write_source(self.or_rows(["0.02", "-0.01", "0.03"]), "l.h.tsv.gz"),
             "not centred on 1"),
            # Ordinary betas near ±1 can be centred on 1; odds ratios are never near 0, betas nearly always are.
            ("near-one", self.write_source(self.or_rows(["0.98", "-1.01", "1.0", "-0.99", "1.02", "0.03", "-0.02"]
                                                        + ["1.0"] * 93), "n.h.tsv.gz"),
             "2 of 100 |beta| are under 0.1"),
            ("odds-ratio", self.write_source(both, "o.h.tsv.gz"), "has its own odds_ratio"),
        ):
            with self.subTest(name=name):
                code, error = self.invoke(review(path), self.dir / f"out-{name}")
                self.assertEqual(code, 2)
                self.assertIn(message, error)

    def test_inverse_se_writes_the_reciprocal_and_keeps_a_cell_that_has_none(self) -> None:
        # GCST90726610's first rows: |beta| x "SE" is the z of P.
        source = self.write_source([
            self.reversal_row(beta="0.02202", standard_error="19.7683923705722", p_value="0.6633",
                              ci_lower="-38.7", ci_upper="38.8"),
            self.reversal_row(beta="-0.03183", standard_error="19.6826892868363", p_value="0.531"),
            # The interval of the corrected SE, 0.05, stays; a P of 0 says only that |z| is large.
            self.reversal_row(beta="3", standard_error="20", p_value="0", ci_lower="2.902", ci_upper="3.098"),
            # An interval as wide as the corrected SE's, but not centred on beta, goes.
            self.reversal_row(beta="0", standard_error="20", p_value="1", ci_lower="-0.05", ci_upper="0.146"),
            self.reversal_row(beta="0.1", standard_error="0", p_value="0.5"),
            self.reversal_row(beta="0.1", standard_error="NA", p_value="0.5"),
        ])
        record, rows = self.repair(source, "inverse_se")
        self.assertAlmostEqual(float(rows[0]["standard_error"]), 0.0505858, places=6)
        self.assertEqual((rows[0]["beta"], rows[0]["ci_lower"], rows[0]["ci_upper"]), ("0.02202", "", ""))
        # se_from_p would keep the wrong SE of a beta of 0.
        self.assertEqual([row["standard_error"] for row in rows[2:]],
                         ["0.050000000000000003", "0.050000000000000003", "0", "NA"])
        self.assertEqual((rows[2]["ci_lower"], rows[2]["ci_upper"]), ("2.902", "3.098"))
        self.assertEqual((rows[3]["ci_lower"], rows[3]["ci_upper"]), ("", ""))
        self.assertEqual((record["repair"], record["fault"]), ("inverse_se", "one_over_se_written_as_se"))
        self.assertEqual((record["rows_scaled"], record["rows_kept_unusable"], record["beta_z_rows"]), (4, 2, 3))

    def test_inverse_se_refuses_a_file_whose_column_holds_the_se(self) -> None:
        source = self.write_source([self.reversal_row(beta="0.02202", standard_error="0.0506", p_value="0.6633")])
        code, error = self.invoke(self.write_review([("A1", source, "inverse_se", "", "", "PMID 1", "reviewed")]),
                                  self.dir / "out")
        self.assertEqual(code, 2)
        self.assertIn("the column does not hold 1/SE", error)

    def test_inverse_se_refuses_a_lost_reciprocal_and_a_file_it_cannot_judge(self) -> None:
        good = self.reversal_row(beta="0.02202", standard_error="19.7683923705722", p_value="0.6633")
        for bad, message in (([self.reversal_row(beta="0.1", standard_error="1e-310", p_value="0.5")], "no usable reciprocal"),
                             ([self.reversal_row(beta="0.1", standard_error="1e-5", p_value="0.5")], "no usable reciprocal"),
                             # A correct SE: both z are near 0, so its P tells nothing, and its interval is its own.
                             ([self.reversal_row(beta="0.001", standard_error="0.1", p_value="0.992021287",
                                                 ci_lower="-0.195", ci_upper="0.197")] * 2, "only 1 of the 3"),
                             ([self.reversal_row(beta="0.1", standard_error="0.01", p_value="0")] * 2, "does not hold 1/SE"),
                             # A P of 0 that both SEs satisfy tells nothing; a P of 1 refuses a |z| that is far from 0.
                             ([self.reversal_row(beta="400", standard_error="0.1", p_value="0",
                                                 ci_lower="399.804", ci_upper="400.196")] * 2, "only 1 of the 3"),
                             ([self.reversal_row(beta="0.1", standard_error="100", p_value="1")] * 2, "does not hold 1/SE")):
            with self.subTest(message=message):
                source = self.write_source([good, *bad])
                code, error = self.invoke(self.write_review([("A1", source, "inverse_se", "", "", "PMID 1", "reviewed")]),
                                          self.dir / "out")
                self.assertEqual(code, 2)
                self.assertIn(message, error)

    def test_an_earlier_inverse_se_copy_stands_only_if_it_passes_todays_checks(self) -> None:
        source = self.write_source([self.reversal_row(beta="0.02202", standard_error="19.7683923705722", p_value="0.6633")])
        record, _ = self.repair(source, "inverse_se")
        path = Path(record["output_file"]).with_name("A1.repair.json")
        path.write_text(json.dumps({**record, "repair_tool_version": "7"}), encoding="utf-8")
        review = self.write_review([("A1", source, "inverse_se", "", "", "PMID 1", "reviewed fault")])
        self.assertEqual(self.invoke(review, path.parent)[0], 0)
        with unittest.mock.patch.object(source_repair, "_check_inverse_se", side_effect=source_repair.RepairError("no")):
            self.assertEqual(self.invoke(review, path.parent)[0], 2)

    def test_only_an_interval_that_encloses_beta_on_its_own_scale_is_scaled(self) -> None:
        common = dict(chromosome="1", base_pair_location="611317", effect_allele="A", other_allele="G",
                      rsid="rs1", n="100", z_score="", p_value="0.5", HetPVal="")
        for repair in ("per_genotype_sd", "linear_0_1"):
            with self.subTest(repair=repair):
                source = self.write_source([
                    dict(common, beta=str(math.log(0.980522)), odds_ratio="0.980522", standard_error="0.03",
                         ci_lower="0.927652", ci_upper="1.03641", effect_allele_frequency="0.5"),
                    dict(common, beta="0.01", odds_ratio="", standard_error="0.02",
                         ci_lower="-0.1", ci_upper="0.1", effect_allele_frequency="0.5"),
                ], name=f"{repair}-interval.h.tsv.gz")
                record, rows = self.repair(source, repair, "25", "75")
                self.assertEqual((rows[0]["ci_lower"], rows[0]["ci_upper"]), ("", ""))
                self.assertEqual(record["intervals_blanked_not_beta_scale"], 1)
                self.assertNotEqual(rows[0]["standard_error"], "")
                divisor = math.sqrt(0.5) if repair == "per_genotype_sd" else 1 / (0.25 * 0.75)
                self.assertAlmostEqual(float(rows[1]["ci_lower"]), -0.1 / divisor if repair == "per_genotype_sd" else -0.1 * divisor)
                self.assertAlmostEqual(float(rows[1]["ci_upper"]), 0.1 / divisor if repair == "per_genotype_sd" else 0.1 * divisor)

    def test_a_row_whose_precision_is_its_p_is_scaled_and_keeps_it(self) -> None:
        source = self.write_source([
            dict(beta=str(math.log(0.980522)), odds_ratio="0.980522", standard_error="NA",
                 ci_lower="0.927652", ci_upper="1.03641", effect_allele_frequency="0.5", p_value="0.5",
                 rsid="rs1", n="100", z_score="", HetPVal="", chromosome="1", base_pair_location="611317",
                 effect_allele="A", other_allele="G"),
        ])
        record, rows = self.repair(source, "per_genotype_sd")
        # The interval is on the odds-ratio scale, so it goes; the engine derives SE from the scaled beta and P.
        self.assertEqual((rows[0]["standard_error"], rows[0]["ci_lower"], rows[0]["ci_upper"]), ("NA", "", ""))
        self.assertAlmostEqual(float(rows[0]["beta"]), math.log(0.980522) / math.sqrt(0.5))
        statistics = row_statistics(resolve_effect_source(COLUMNS), RowCells(
            effect=float(rows[0]["beta"]), odds_ratio=0.980522, p_value=0.5))
        self.assertTrue(statistics.se_from_p_value)
        self.assertEqual((record["rows_scaled"], record["rows_kept_unusable"]), (1, 0))

    def test_a_scale_repair_refuses_to_take_away_a_usable_precision(self) -> None:
        source = self.write_source([
            dict(beta="0.1", odds_ratio="", standard_error="1.7e308", ci_lower="", ci_upper="",
                 effect_allele_frequency="0.5", p_value="", rsid="rs1", n="100", z_score="", HetPVal="",
                 chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G"),
        ])
        # At p=1/2 the SE is multiplied by sqrt(2), past the largest double: the row would lose it.
        table = self.write_review([("A1", source, "per_genotype_sd", "", "", "PMID 1", "reviewed")])
        code, error = self.invoke(table, self.dir / "refused")
        self.assertEqual(code, 2)
        self.assertIn("would take away the row's usable precision", error)
        self.assertFalse((self.dir / "refused" / "A1.h.tsv.gz").exists())

    def test_a_row_the_engine_cannot_use_is_kept_as_it_is_and_counted(self) -> None:
        # GCST005529 line 58: beta and SE of zero, equal bounds; the engine leaves it out already.
        path = self.dir / "unusable.h.tsv.gz"
        header = ("chromosome", "base_pair_location", "p_value", "beta", "standard_error", "odds_ratio",
                  "ci_lower", "ci_upper", "effect_allele_frequency")
        lines = [
            "10\t3702733\t0.999252150719302\t0.0\t0.0\t1.0\t1.0000000000000000\t1.0000000000000000\t0.478429973",
            "10\t3702734\t0.05\t0.15\t0.3\t1.16\t-0.15\t0.45\t0.2",
            "10\t3702735\t0.05\t\t0.3\t\t\t\t0.2",
        ]
        with gzip.open(path, "wb") as handle:
            handle.write(("\t".join(header) + "\n" + "\n".join(lines) + "\n").encode())
        statistics = row_statistics(resolve_effect_source(header), RowCells(
            effect=0.0, standard_error=0.0, odds_ratio=1.0, ci_lower=1.0, ci_upper=1.0, p_value=0.999252150719302))
        self.assertIsNone(statistics.se, "the engine has no precision for the first row")
        record, rows = self.repair(path, "linear_0_1", "10619", "15145")
        with gzip.open(self.dir / "out-linear_0_1" / "A1.h.tsv.gz", "rb") as handle:
            written = handle.read().decode().splitlines()
        self.assertEqual(written[1], lines[0])
        self.assertEqual(written[3], lines[2])
        self.assertNotEqual(written[2], lines[1])
        self.assertEqual((record["rows_scaled"], record["rows_kept_unusable"]), (1, 2))

    def test_quoted_numeric_cells_are_refused_not_read_as_missing(self) -> None:
        path = self.dir / "quoted.h.tsv.gz"
        with gzip.open(path, "wt", newline="") as handle:
            handle.write("\t".join(COLUMNS) + "\r\n")
            handle.write('1\t1\tA\tG\t0.1\t0.02\t-0.1\t0.1\t"0.25"\t1e-8\t\t\t\t\t\r\n')
        table = self.write_review([("A1", path, "per_genotype_sd", "", "", "PMID 1", "reviewed")])
        code, error = self.invoke(table, self.dir / "refused")
        self.assertEqual(code, 2)
        self.assertIn("quoted numeric", error)
        self.assertFalse((self.dir / "refused" / "A1.h.tsv.gz").exists())

    def test_linear_0_1_uses_the_reviewed_case_fraction(self) -> None:
        source = self.write_source([
            dict(beta="0.15", standard_error="0.3", ci_lower="-0.15", ci_upper="0.45",
                 effect_allele_frequency="0.2", p_value="0.05", rsid="rs1", n="100", z_score="0.5",
                 chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G"),
        ])
        record, rows = self.repair(source, "linear_0_1", "25", "75")
        # k=1/4, so the multiplier is 16/3 and the four worked values are 0.8, 1.6, -0.8 and 2.4.
        for column, expected in (("beta", 0.8), ("standard_error", 1.6), ("ci_lower", -0.8), ("ci_upper", 2.4)):
            self.assertAlmostEqual(float(rows[0][column]), expected)
        self.assertEqual(record["rows_scaled"], 1)
        self.assertEqual(record["case_fraction"], 0.25)

    def test_scale_repairs_refuse_an_odds_ratio_effect(self) -> None:
        for repair in ("per_genotype_sd", "linear_0_1"):
            with self.subTest(repair=repair):
                source = self.write_source([
                    dict(beta="", odds_ratio="1.2", standard_error="0.3", ci_lower="", ci_upper="",
                         effect_allele_frequency="0.2", p_value="0.05", rsid="rs1", n="100", z_score="",
                         chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G"),
                ], name=f"{repair}.h.tsv.gz")
                before = sha256(source)
                table = self.write_review([("A1", source, repair, "25", "75", "PMID 1", "reviewed")])
                code, error = self.invoke(table, self.dir / "refused")
                self.assertEqual(code, 2)
                self.assertIn("odds ratio", error)
                self.assertFalse((self.dir / "refused" / "A1.h.tsv.gz").exists())
                self.assertEqual(sha256(source), before)

    def test_linear_0_1_refuses_missing_or_zero_counts(self) -> None:
        source = self.write_source([
            dict(beta="0.15", standard_error="0.3", ci_lower="", ci_upper="",
                 effect_allele_frequency="0.2", p_value="0.05", rsid="rs1", n="100", z_score="0.5",
                 chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G"),
        ])
        for cases, controls in (("", "75"), ("25", ""), ("0", "75"), ("25", "0"), ("-1", "75"), ("x", "75")):
            with self.subTest(cases=cases, controls=controls):
                table = self.write_review([("A1", source, "linear_0_1", cases, controls, "PMID 1", "reviewed")])
                code, error = self.invoke(table, self.dir / "refused")
                self.assertEqual(code, 2)
                self.assertIn("case and control counts", error)

    def test_repeated_analysis_and_overwriting_an_input_are_refused(self) -> None:
        source = self.write_source([
            dict(beta="0.15", standard_error="0.3", ci_lower="", ci_upper="",
                 effect_allele_frequency="0.2", p_value="0.05", rsid="rs1", n="100", z_score="0.5",
                 chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G"),
        ])
        before = sha256(source)
        repeated = self.write_review([
            ("A1", source, "se_from_p", "", "", "PMID 1", "first"),
            ("A1", source, "linear_0_1", "25", "75", "PMID 1", "second"),
        ])
        code, error = self.invoke(repeated, self.dir / "out")
        self.assertEqual(code, 2)
        self.assertIn("repeated analysis_id", error)
        overwrite = self.write_review([("A1", source, "se_from_p", "", "", "PMID 1", "reviewed")])
        code, error = self.invoke(overwrite, self.dir)
        self.assertEqual(code, 2)
        self.assertIn("overwrite the input", error)
        self.assertEqual(sha256(source), before)

    def test_a_ragged_source_row_is_refused(self) -> None:
        source = self.dir / "ragged.h.tsv.gz"
        with gzip.open(source, "wt") as handle:
            handle.write("\t".join(COLUMNS) + "\n1\t20\n")
        table = self.write_review([("A1", source, "se_from_p", "", "", "PMID 1", "reviewed")])
        code, error = self.invoke(table, self.dir / "out")
        self.assertEqual(code, 2)
        self.assertIn(f"expected {len(COLUMNS)}", error)
        self.assertFalse((self.dir / "out" / "A1.h.tsv.gz").exists())

    def test_neff_z_to_log_or_doubles_effects_and_checks_the_effective_sample_size(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="200", z_score="2.5", p_value="0.01", HetPVal="")
        rows = [dict(common, beta="0.25", odds_ratio="", standard_error="0.1",
                     ci_lower="0", ci_upper="0.5", effect_allele_frequency="0.5") for _ in range(4)]
        source = self.write_source(rows, "neff.h.tsv.gz")
        record, repaired = self.repair(source, "neff_z_to_log_or", "100", "100")
        # N=200 and k=1/2 give Neff=200. With p=1/2 and SE=1/10,
        # 2p(1-p)SE^2=1/200, so the guard passes. Beta=2x and Z is unchanged.
        self.assertAlmostEqual(float(repaired[0]["beta"]), 0.5)
        self.assertAlmostEqual(float(repaired[0]["standard_error"]), 0.2)
        self.assertAlmostEqual(float(repaired[0]["ci_lower"]), 0.0)
        self.assertAlmostEqual(float(repaired[0]["ci_upper"]), 1.0)
        self.assertEqual(record["neff_precision_rows"], 4)
        self.assertAlmostEqual(record["neff_observed"], 200.0)
        self.assertAlmostEqual(record["neff_expected"], 200.0)
        bad = self.write_source([dict(rows[0], standard_error="0.2")], "neff-bad.h.tsv.gz")
        table = self.write_review([("A1", bad, "neff_z_to_log_or", "100", "100", "PMID 1", "reviewed")])
        code, error = self.invoke(table, self.dir / "neff-refused")
        self.assertEqual(code, 2)
        self.assertIn("more than 15%", error)
        self.assertFalse((self.dir / "neff-refused" / "A1.h.tsv.gz").exists())

    def test_the_neff_guard_takes_its_median_over_frequencies_from_005_to_095(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="200", z_score="2.5", p_value="0.01", HetPVal="", odds_ratio="",
                      ci_lower="", ci_upper="", beta="0.25")
        # Four common rows give 2pq SE^2 = 1/200, which is Neff for 100 cases and 100 controls.
        # Five rare rows (p=0.01, SE=0.1) give 0.000198: over all nine rows the median is theirs
        # and the implied Neff is 5,051, far from 200. The rule reads only 0.05 <= p <= 0.95.
        rows = [dict(common, standard_error="0.1", effect_allele_frequency="0.5") for _ in range(4)]
        rows += [dict(common, standard_error="0.1", effect_allele_frequency="0.01") for _ in range(5)]
        source = self.write_source(rows, "neff-rare.h.tsv.gz")
        record, repaired = self.repair(source, "neff_z_to_log_or", "100", "100")
        self.assertEqual(record["neff_precision_rows"], 4)
        self.assertAlmostEqual(record["neff_observed"], 200.0)
        self.assertEqual(len(repaired), 9)

    def test_one_confidence_bound_is_blanked_alone_and_the_row_keeps_its_association(self) -> None:
        path = self.dir / "one-bound.h.tsv.gz"
        header = ("chromosome", "base_pair_location", "effect_allele", "other_allele", "beta",
                  "standard_error", "ci_lower", "effect_allele_frequency", "p_value")
        with gzip.open(path, "wt", newline="") as handle:
            handle.write("\t".join(header) + "\n")
            handle.write("1\t10\tA\tG\t0.15\t0.3\t-0.15\t0.2\t0.05\n")
        record, rows = self.repair(path, "linear_0_1", "25", "75")
        # k=1/4: beta and SE times 16/3 are 0.8 and 1.6; the lone bound is no interval, so it goes.
        self.assertAlmostEqual(float(rows[0]["beta"]), 0.8)
        self.assertAlmostEqual(float(rows[0]["standard_error"]), 1.6)
        self.assertEqual(rows[0]["ci_lower"], "")
        self.assertEqual((rows[0]["chromosome"], rows[0]["p_value"]), ("1", "0.05"))
        self.assertEqual(record["intervals_blanked_not_beta_scale"], 1)
        statistics = row_statistics(resolve_effect_source(header), RowCells(
            effect=float(rows[0]["beta"]), standard_error=float(rows[0]["standard_error"])))
        self.assertAlmostEqual(statistics.se, 1.6)

    def test_padded_numbers_are_numbers_and_engine_missing_tokens_are_missing(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="200", z_score="", odds_ratio="", HetPVal="", ci_lower="", ci_upper="")
        source = self.write_source([
            dict(common, beta=" 0.5 ", standard_error="0.1", effect_allele_frequency=" 0.5 ", p_value="0.05"),
            dict(common, beta="0.5", standard_error="0.1", effect_allele_frequency=".", p_value="0.05"),
        ], "padded-af.h.tsv.gz")
        record, rows = self.repair(source, "per_genotype_sd")
        # At p=1/2, sqrt(2p(1-p)) = sqrt(1/2): 0.5 and 0.1 become 0.7071... and 0.1414...
        self.assertAlmostEqual(float(rows[0]["beta"]), 0.7071067811865476)
        self.assertAlmostEqual(float(rows[0]["standard_error"]), 0.14142135623730953)
        self.assertEqual(rows[0]["effect_allele_frequency"], " 0.5 ")
        self.assertEqual((rows[1]["beta"], rows[1]["standard_error"]), ("", ""))
        self.assertEqual((record["rows_scaled"], record["rows_blanked_no_frequency"]), (1, 1))

        source = self.write_source([
            dict(common, beta="1.959963984540054", standard_error="0.1", effect_allele_frequency="0.5",
                 p_value=" 0.05 "),
            dict(common, beta="0.5", standard_error="0.1", effect_allele_frequency="0.5", p_value="."),
            dict(common, beta="0.5", standard_error="0.1", effect_allele_frequency="0.5", p_value="None"),
            dict(common, beta=" 0 ", standard_error="0.1", effect_allele_frequency="0.5", p_value="0.5"),
        ], "padded-p.h.tsv.gz")
        record, rows = self.repair(source, "se_from_p")
        self.assertEqual(rows[0]["standard_error"], "")
        self.assertEqual([row["standard_error"] for row in rows[1:]], ["0.1", "0.1", "0.1"])
        self.assertEqual(record["se_blanked"], 1)
        self.assertEqual(record["se_retained_missing_p"], 2)
        self.assertEqual(record["se_retained_invalid_p"], 0)
        self.assertEqual(record["se_retained_beta_zero"], 1)

    def test_unchanged_cells_and_rows_keep_their_bytes_and_line_endings(self) -> None:
        path = self.dir / "crlf.h.tsv.gz"
        lines = [
            "\t".join(COLUMNS),
            "1\t10\tA\tG\t1.959963984540054\t0.100\t1.7\t2.2\t0.20\t0.05\trs1\t1000\t19.6\t\t",
            "2\t20\tC\tT\t0.30\t0.20\t0.10\t0.50\t0.30\t0\trs2\t1001\t1.5\t\t",
            "3\t30\tA\tC\t0.40\t0.30\t0.20\t0.60\t0.40\t1\trs3\t1002\t1.3\t\t",
        ]
        raw = "\r\n".join(lines).encode() + b"\r\n"
        with gzip.open(path, "wb") as handle:
            handle.write(raw)
        self.repair(path)
        with gzip.open(self.dir / "out-se_from_p" / "A1.h.tsv.gz", "rb") as handle:
            written = handle.read()
        before, after = raw.split(b"\r\n"), written.split(b"\r\n")
        self.assertEqual(len(after), len(before))
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[1], b"1\t10\tA\tG\t1.959963984540054\t\t\t\t0.20\t0.05\trs1\t1000\t19.6\t\t")
        self.assertEqual(after[2:], before[2:])

    def test_a_repeat_with_another_review_fails_and_names_what_differs(self) -> None:
        source = self.write_source([
            dict(beta="0.15", standard_error="0.3", ci_lower="", ci_upper="",
                 effect_allele_frequency="0.2", p_value="0.05", rsid="rs1", n="100", z_score="0.5",
                 chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G"),
        ])
        out = self.dir / "repeat"
        first = self.write_review([("A1", source, "linear_0_1", "25", "75", "PMID 1", "reviewed")])
        self.assertEqual(self.invoke(first, out), (0, ""))
        copy = sha256(out / "A1.h.tsv.gz")
        self.assertEqual(self.invoke(first, out), (0, ""), "the same review again is already done")
        revised = self.write_review([("A1", source, "linear_0_1", "50", "50", "PMID 1", "reviewed")])
        code, error = self.invoke(revised, out)
        self.assertEqual(code, 2)
        self.assertIn("case_fraction", error)
        reason = self.write_review([("A1", source, "linear_0_1", "25", "75", "PMID 1", "re-reviewed")])
        code, error = self.invoke(reason, out)
        self.assertEqual(code, 2)
        self.assertIn("reason", error)
        other = self.write_source([
            dict(beta="0.25", standard_error="0.3", ci_lower="", ci_upper="",
                 effect_allele_frequency="0.2", p_value="0.05", rsid="rs1", n="100", z_score="0.5",
                 chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G"),
        ], "other.h.tsv.gz")
        moved = self.write_review([("A1", other, "linear_0_1", "25", "75", "PMID 1", "reviewed")])
        code, error = self.invoke(moved, out)
        self.assertEqual(code, 2)
        self.assertIn("source_sha256", error)
        self.assertEqual(sha256(out / "A1.h.tsv.gz"), copy)

    def test_a_genome_wide_source_is_read_once_and_banded_across_processes(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="100", z_score="", p_value="0.5", HetPVal="", odds_ratio="",
                      ci_lower="", ci_upper="", effect_allele_frequency="0.5")
        rows = [dict(common, beta=str(index / 1000), standard_error="0.02") for index in range(20_000)]
        source = self.write_source(rows, "wide.h.tsv.gz")
        opened: list[int] = []
        original_open = source_repair._open_source

        class Counting(io.RawIOBase):
            def __init__(self, raw) -> None:
                self.raw = raw

            def readinto(self, buffer) -> int:
                count = self.raw.readinto(buffer)
                opened[-1] += count
                return count

            def readable(self) -> bool:
                return True

            def close(self) -> None:
                self.raw.close()
                super().close()

        def counting(path):
            opened.append(0)
            return Counting(original_open(path))

        # 2pq SE^2 = 0.5 * 0.0004 = 1/5000 is Neff for 2,500 cases and 2,500 controls.
        table = self.write_review([("A1", source, "neff_z_to_log_or", "2500", "2500", "PMID 1", "reviewed")])
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch.object(source_repair, "_open_source", counting))
            stack.enter_context(unittest.mock.patch.object(source_repair, "BAND_BYTES", 8192))
            stack.enter_context(contextlib.redirect_stdout(output))
            code = source_repair.main([str(table), "--out-dir", str(self.dir / "wide"), "--jobs", "4"])
        self.assertEqual(code, 0)
        self.assertEqual(opened, [source.stat().st_size], "one open, every byte read once")
        summary = json.loads(output.getvalue().splitlines()[0])
        self.assertGreater(summary["bands"], 50)
        self.assertGreater(summary["processes"], 1)
        with gzip.open(self.dir / "wide" / "A1.h.tsv.gz", "rt", newline="") as handle:
            repaired = list(csv.DictReader(handle, delimiter="\t"))
        self.assertEqual([float(row["beta"]) for row in repaired], [index / 500 for index in range(20_000)])

    def test_several_files_are_each_read_by_a_process_of_their_own_and_repaired_alike(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="100", z_score="", p_value="0.5", HetPVal="", odds_ratio="",
                      ci_lower="", ci_upper="", effect_allele_frequency="0.25")
        rows = [dict(common, beta=str(index / 1000), standard_error="0.02") for index in range(3_000)]
        sources = [self.write_source(rows, f"F{index}.h.tsv.gz") for index in range(3)]
        table = self.write_review([(f"F{index}", path, "per_genotype_sd", "", "", "PMID 1", "reviewed")
                                   for index, path in enumerate(sources)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = source_repair.main([str(table), "--out-dir", str(self.dir / "many"), "--jobs", "12"])
        self.assertEqual(code, 0)
        summaries = [json.loads(line) for line in output.getvalue().splitlines()[:3]]
        # Threads of one process would serialise the files' reading on its GIL.
        self.assertEqual(len({summary["reader_pid"] for summary in summaries} | {os.getpid()}), 4)
        code, _ = self.invoke(table, self.dir / "one")
        self.assertEqual(code, 0)
        for index in range(3):
            with gzip.open(self.dir / "many" / f"F{index}.h.tsv.gz") as many, gzip.open(self.dir / "one" / f"F{index}.h.tsv.gz") as one:
                self.assertEqual(many.read(), one.read())

    def test_missing_tokens_are_the_engines(self) -> None:
        self.assertEqual(set(source_repair.MISSING_TOKENS), {token.encode() for token in MISSING_STATISTICS})

    def test_se_from_p_single_cohort_changes_only_hetpval_one_rows(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      beta="1.959963984540054", odds_ratio="", standard_error="0.1",
                      ci_lower="-0.1", ci_upper="0.1", effect_allele_frequency="0.5",
                      rsid="rs1", n="200", z_score="19.6")
        source = self.write_source([
            dict(common, p_value="0.05", HetPVal="1"),
            dict(common, p_value="0.05", HetPVal="0.2"),
            dict(common, p_value="0", HetPVal="1"),
        ], "cohort.h.tsv.gz")
        record, rows = self.repair(source, "se_from_p_single_cohort")
        self.assertEqual((rows[0]["standard_error"], rows[0]["ci_lower"], rows[0]["ci_upper"]), ("", "", ""))
        for index in (1, 2):
            self.assertEqual(rows[index]["standard_error"], "0.1")
            self.assertEqual(rows[index]["ci_lower"], "-0.1")
        self.assertEqual(record["se_blanked"], 1)
        self.assertEqual(record["se_retained_multiple_cohorts"], 1)
        self.assertEqual(record["se_retained_p_zero"], 1)

    def test_se_from_p_single_cohort_refuses_a_file_without_hetpval(self) -> None:
        path = self.dir / "no-het.h.tsv.gz"
        columns = tuple(column for column in COLUMNS if column != "HetPVal")
        with gzip.open(path, "wt", newline="") as handle:
            handle.write("\t".join(columns) + "\n")
            handle.write("\t".join("0.5" if column == "p_value" else "" for column in columns) + "\n")
        table = self.write_review([("A1", path, "se_from_p_single_cohort", "", "", "PMID 1", "reviewed")])
        code, error = self.invoke(table, self.dir / "refused")
        self.assertEqual(code, 2)
        self.assertIn("HetPVal", error)
        self.assertFalse((self.dir / "refused" / "A1.h.tsv.gz").exists())

    def test_one_publication_wins_and_concurrent_runs_leave_a_matching_copy_and_record(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="100", z_score="", p_value="0.5", HetPVal="")
        rows = [dict(common, beta="0.1", odds_ratio="", standard_error="0.02",
                     ci_lower="-0.1", ci_upper="0.1", effect_allele_frequency="0.5") for _ in range(100_000)]
        source = self.write_source(rows, "first.h.tsv.gz")
        out = self.dir / "shared"
        review = source_repair.ReviewedRepair("A1", source, "per_genotype_sd", "", "", "PMID 1", "reviewed")
        with ThreadPoolExecutor(2) as pool:
            records = list(pool.map(lambda review: source_repair.repair_file(review, out), [review, review]))
        record = json.loads((out / "A1.repair.json").read_text())
        self.assertEqual(record["output_sha256"], sha256(out / "A1.h.tsv.gz"))
        self.assertEqual(records, [record, record])
        complete = sha256(out / "A1.h.tsv.gz")

        # A copy made for another review, or from other source bytes, is not this one.
        second = self.write_source(rows, "second.h.tsv.gz")
        other = source_repair.ReviewedRepair("A1", source, "per_genotype_sd", "", "", "PMID 2", "another review")
        with self.assertRaises(source_repair.RepairError) as raised:
            source_repair.repair_file(other, out)
        self.assertIn("source", str(raised.exception))
        self.assertIn("reason", str(raised.exception))
        moved = source_repair.ReviewedRepair("A1", second, "per_genotype_sd", "", "", "PMID 1", "reviewed")
        with self.assertRaises(source_repair.RepairError) as raised:
            source_repair.repair_file(moved, out)
        self.assertIn("source_sha256", str(raised.exception))
        self.assertEqual(sha256(out / "A1.h.tsv.gz"), complete)

        racing = self.dir / "racing"
        outcomes = []
        with ThreadPoolExecutor(2) as pool:
            for future in [pool.submit(source_repair.repair_file, each, racing) for each in (review, moved)]:
                try:
                    outcomes.append(future.result()["source_sha256"])
                except source_repair.RepairError as error:
                    outcomes.append(str(error))
        won = json.loads((racing / "A1.repair.json").read_text())["source_sha256"]
        self.assertIn(won, outcomes, "the winner returns its own record")
        self.assertEqual(sum("source_sha256" in outcome for outcome in outcomes), 1, "the loser fails")

    def test_se_from_p_keeps_rows_it_cannot_derive_and_records_every_kind(self) -> None:
        source = self.write_source([
            dict(beta="1.959963984540054", standard_error="0.1", ci_lower="1.7", ci_upper="2.2",
                 effect_allele_frequency="0.2", p_value="0.05", rsid="rs1", n="1000", z_score="19.6",
                 chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G"),
            dict(beta="0.3", standard_error="0.2", ci_lower="0.1", ci_upper="0.5",
                 effect_allele_frequency="0.3", p_value="0", rsid="rs2", n="1001", z_score="1.5",
                 chromosome="2", base_pair_location="20", effect_allele="C", other_allele="T"),
            dict(beta="0.4", standard_error="0.3", ci_lower="0.2", ci_upper="0.6",
                 effect_allele_frequency="0.4", p_value="1e-400", rsid="rs3", n="1002", z_score="1.3",
                 chromosome="3", base_pair_location="30", effect_allele="A", other_allele="C"),
            dict(beta="0", standard_error="0.4", ci_lower="-0.2", ci_upper="0.2",
                 effect_allele_frequency="0.25", p_value="0.05", rsid="rs4", n="1003", z_score="0",
                 chromosome="4", base_pair_location="40", effect_allele="G", other_allele="T"),
            dict(beta="0.5", standard_error="0.5", ci_lower="0.2", ci_upper="0.8",
                 effect_allele_frequency="0.35", p_value="1", rsid="rs5", n="1004", z_score="1",
                 chromosome="5", base_pair_location="50", effect_allele="A", other_allele="T"),
            dict(beta="0.6", standard_error="0.6", ci_lower="0.3", ci_upper="0.9",
                 effect_allele_frequency="0.45", p_value="not-a-number", rsid="rs6", n="1005", z_score="1",
                 chromosome="6", base_pair_location="60", effect_allele="C", other_allele="G"),
            dict(beta="0.7", standard_error="0.7", ci_lower="0.4", ci_upper="1.0",
                 effect_allele_frequency="0.45", p_value="", rsid="rs7", n="1006", z_score="1",
                 chromosome="7", base_pair_location="70", effect_allele="C", other_allele="G"),
            dict(beta="0.8", standard_error="0.8", ci_lower="0.5", ci_upper="1.1",
                 effect_allele_frequency="0.45", p_value="NA", rsid="rs8", n="1007", z_score="1",
                 chromosome="8", base_pair_location="80", effect_allele="C", other_allele="G"),
        ])
        with gzip.open(source, "rt", newline="") as handle:
            original = list(csv.DictReader(handle, delimiter="\t"))
        original_sha = sha256(source)
        record, rows = self.repair(source)

        self.assertEqual(len(rows), len(original))
        self.assertEqual((rows[0]["standard_error"], rows[0]["ci_lower"], rows[0]["ci_upper"]), ("", "", ""))
        for index in range(1, len(rows)):
            self.assertEqual(
                tuple(rows[index][column] for column in ("standard_error", "ci_lower", "ci_upper")),
                tuple(original[index][column] for column in ("standard_error", "ci_lower", "ci_upper")),
            )
        for before, after in zip(original, rows):
            self.assertEqual(tuple(after[column] for column in UNCHANGED),
                             tuple(before[column] for column in UNCHANGED))
        self.assertEqual(record["rows_read"], 8)
        self.assertEqual(record["rows_written"], 8)
        self.assertEqual(record["rows_lost"], 0)
        self.assertEqual(record["se_blanked"], 1)
        self.assertEqual(record["se_retained_p_zero"], 2)
        self.assertEqual(record["se_retained_beta_zero"], 1)
        self.assertEqual(record["se_retained_p_one"], 1)
        self.assertEqual(record["se_retained_missing_p"], 2)
        self.assertEqual(record["se_retained_invalid_p"], 1)
        self.assertEqual(record["source_sha256"], original_sha)
        self.assertEqual(record["output_sha256"], sha256(self.dir / "out-se_from_p" / "A1.h.tsv.gz"))
        self.assertEqual((record["fault"], record["repair"]), ("rounded_se", "se_from_p"))
        self.assertEqual((record["source"], record["reason"]), ("PMID 1", "reviewed fault"))
        self.assertEqual(record["repair_tool_version"], source_repair.REPAIR_TOOL_VERSION)

        # The engine's own precedence rule derives the intended SE on the blanked row,
        # and still prefers the reported SE where P is zero (stores#643).
        with gzip.open(self.dir / "out-se_from_p" / "A1.h.tsv.gz", "rt") as handle:
            header = handle.readline().rstrip("\n").split("\t")
            first = dict(zip(header, handle.readline().rstrip("\n").split("\t")))
            second = dict(zip(header, handle.readline().rstrip("\n").split("\t")))
        effect = resolve_effect_source(header)
        derived = row_statistics(effect, RowCells(effect=float(first["beta"]), p_value=float(first["p_value"])))
        kept = row_statistics(effect, RowCells(
            effect=float(second["beta"]), standard_error=float(second["standard_error"]),
            ci_lower=float(second["ci_lower"]), ci_upper=float(second["ci_upper"]), p_value=0.0,
        ))
        self.assertAlmostEqual(derived.beta, 1.959963984540054)
        self.assertAlmostEqual(derived.se, 1.0)
        self.assertTrue(derived.se_from_p_value)
        self.assertEqual(kept.se, 0.2)
        self.assertFalse(kept.se_from_p_value)

    def engine_statistics(self, path: Path) -> list:
        """Each repaired row's (beta, se) as the engine's row rule reads it."""
        def cell(text: str) -> float | None:
            text = text.strip()
            return None if text in MISSING_STATISTICS else float(text)

        with gzip.open(path, "rt", newline="") as handle:
            rows = list(csv.DictReader(handle, delimiter="\t"))
        source = resolve_effect_source(list(rows[0]))
        return [row_statistics(source, RowCells(
            effect=cell(row["beta"]), odds_ratio=cell(row.get("odds_ratio", "")),
            standard_error=cell(row["standard_error"]), ci_lower=cell(row["ci_lower"]),
            ci_upper=cell(row["ci_upper"]), p_value=cell(row["p_value"]),
        )) for row in rows]

    def test_se_from_p_keeps_the_reported_se_where_the_engine_derives_none(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      beta="0.3", odds_ratio="", standard_error="0.02", ci_lower="0.26", ci_upper="0.34",
                      effect_allele_frequency="0.5", rsid="rs1", n="200", z_score="", HetPVal="1")
        for repair in ("se_from_p", "se_from_p_single_cohort"):
            with self.subTest(repair=repair):
                # The engine halves P: 5e-324 and 3e-324 both become zero, and no SE follows.
                source = self.write_source([
                    dict(common, p_value="5e-324"), dict(common, p_value="3e-324"), dict(common, p_value="1e-300"),
                ], f"{repair}-tiny.h.tsv.gz")
                record, rows = self.repair(source, repair)
                self.assertEqual([row["standard_error"] for row in rows], ["0.02", "0.02", ""])
                self.assertEqual([row["ci_lower"] for row in rows], ["0.26", "0.26", ""])
                self.assertEqual((record["se_blanked"], record["se_retained_no_derived_se"]), (1, 2))
                statistics = self.engine_statistics(self.dir / f"out-{repair}" / "A1.h.tsv.gz")
                self.assertEqual([s.se for s in statistics[:2]], [0.02, 0.02])
                self.assertTrue(statistics[2].se_from_p_value and statistics[2].se > 0)

    def test_se_from_p_takes_the_smallest_normal_double_for_a_beta_of_zero(self) -> None:
        # A source that rounds a beta to 0 may write it as +-2.2250738585072014e-308 (DBL_MIN). Its
        # |beta| / z(P) is about 1e-308, 0 in the Store's dtype, so the reported SE stays, as for an
        # exact 0 (#643). Nor is an SE blanked whose derived SE is not positive as a float32.
        tiny = "2.2250738585072014e-308"
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      odds_ratio="", standard_error="0.02", ci_lower="-0.04", ci_upper="0.04",
                      effect_allele_frequency="0.5", rsid="rs1", n="200", z_score="", HetPVal="1")
        rows_in = [dict(common, beta=tiny, p_value="0.5"), dict(common, beta=f"-{tiny}", p_value="0.5"),
                   dict(common, beta=tiny, p_value="1"), dict(common, beta=f"-{tiny}", p_value="1"),
                   dict(common, beta="1e-300", p_value="0.5"), dict(common, beta="0.3", p_value="1e-6")]
        for repair in ("se_from_p", "se_from_p_single_cohort"):
            with self.subTest(repair=repair):
                source = self.write_source(rows_in, f"{repair}-dbl-min.h.tsv.gz")
                record, rows = self.repair(source, repair)
                self.assertEqual([row["standard_error"] for row in rows], ["0.02"] * 5 + [""])
                self.assertEqual([row["ci_lower"] for row in rows], ["-0.04"] * 5 + [""])
                self.assertEqual([row["beta"] for row in rows], [r["beta"] for r in rows_in])
                self.assertEqual((record["se_blanked"], record["se_retained_beta_zero"], record["se_retained_p_one"],
                                  record["se_retained_no_derived_se"]), (1, 2, 2, 1))
                statistics = self.engine_statistics(self.dir / f"out-{repair}" / "A1.h.tsv.gz")
                self.assertEqual([s.se for s in statistics[:5]], [0.02] * 5)

    def test_an_earlier_se_from_p_copy_stands_only_if_this_version_writes_the_same_text(self) -> None:
        # Version 7 keeps the SE of a beta of +-DBL_MIN, and of one whose derived SE is 0 as a float32 (#643). A version 5 or 6 copy of a file with no
        # number that small stands unread; one whose file has such a number stands only if this version
        # writes the same text, however it was compressed, and keeps the version that made it; a copy that
        # blanked such a row is refused.
        tiny = "2.2250738585072014e-308"
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      odds_ratio="", standard_error="0.02", ci_lower="", ci_upper="",
                      effect_allele_frequency="0.5", rsid="rs1", n="200", z_score="", HetPVal="1")
        cases = (("plain", [dict(common, beta="0.3", p_value="1e-6")], False, 0),
                 ("tiny-p", [dict(common, beta="0.3", p_value="1e-310")], True, 0),
                 ("dbl-min-p-one", [dict(common, beta=tiny, p_value="1")], True, 0),
                 ("dbl-min-blanked", [dict(common, beta=tiny, p_value="0.5")], True, 2),
                 ("float32-zero-blanked", [dict(common, beta="1e-60", p_value="0.5")], True, 2))
        for name, rows_in, remade, expected in cases:
            for version in ("5", "6"):
                with self.subTest(name=name, version=version):
                    source = self.write_source(rows_in, f"{name}.h.tsv.gz")
                    out = self.dir / f"earlier-{name}-{version}"
                    table = self.write_review([("A1", source, "se_from_p", "", "", "PMID 1", "reviewed")])
                    self.assertEqual(self.invoke(table, out), (0, ""))
                    path, copy = out / "A1.repair.json", out / "A1.h.tsv.gz"
                    record = json.loads(path.read_text())
                    with gzip.open(copy, "rt", newline="") as handle:
                        text = handle.read()
                    if name.endswith("-blanked"):  # as version 6 wrote it: the SE blanked
                        text = text.replace("\t0.02\t", "\t\t")
                    with gzip.open(copy, "wt", newline="", compresslevel=1) as handle:  # compressed otherwise
                        handle.write(text)
                    record.update(output_sha256=sha256(copy), output_bytes=copy.stat().st_size)
                    path.write_text(json.dumps({**record, "repair_tool_version": version}))
                    calls = []
                    real = source_repair.stream

                    def counted(*args, **kwargs):
                        calls.append(args[0])
                        return real(*args, **kwargs)

                    with unittest.mock.patch.object(source_repair, "stream", side_effect=counted):
                        code, error = self.invoke(table, out)
                    self.assertEqual(code, expected, error)
                    self.assertEqual(len(calls), int(remade))
                    if expected == 0:
                        self.assertEqual(json.loads(path.read_text())["repair_tool_version"], version)
                    else:
                        self.assertIn("repair_tool_version", error)
                    self.assertEqual(sorted(p.name for p in out.iterdir() if not p.name.startswith(".")),
                                     ["A1.h.tsv.gz", "A1.repair.json"])

    def test_per_genotype_sd_with_a_missing_frequency_blanks_the_odds_ratio_too(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      beta="0.25", odds_ratio="1.2840254166877414", standard_error="0.05",
                      ci_lower="0.15", ci_upper="0.35", p_value="1e-6", rsid="rs1", n="200", z_score="", HetPVal="")
        source = self.write_source([
            dict(common, effect_allele_frequency="NA"), dict(common, effect_allele_frequency="0.5"),
        ], "or-fallback.h.tsv.gz")
        record, rows = self.repair(source, "per_genotype_sd")
        self.assertEqual(rows[0]["odds_ratio"], "")
        self.assertEqual(rows[1]["odds_ratio"], common["odds_ratio"])
        self.assertEqual(record["rows_blanked_no_frequency"], 1)
        statistics = self.engine_statistics(self.dir / "out-per_genotype_sd" / "A1.h.tsv.gz")
        self.assertIsNone(statistics[0].beta, "the blanked row has no effect left for the engine to read")
        self.assertAlmostEqual(statistics[1].beta, 0.25 / math.sqrt(0.5))

    def test_per_genotype_sd_lmor_matches_the_worked_check(self) -> None:
        # GCST009979's rs11515172-C: -0.0830 per SD of genotype at frequency 0.239, put through a
        # log-odds conversion meant for per-allele effects, is -0.0641 per allele in log odds.
        row = dict(chromosome="9", base_pair_location="11256041", effect_allele="C", other_allele="T",
                   beta="-0.0829907876223012", odds_ratio="0.92036", standard_error="0.0150918579668724",
                   ci_lower="0.893534", ci_upper="0.947991", effect_allele_frequency="0.238574",
                   p_value="3.81856335045978e-08", rsid="rs11515172", n="", z_score="", HetPVal="")
        source = self.write_source([row], "lmor.h.tsv.gz")
        record, rows = self.repair(source, "per_genotype_sd_lmor", "29475", "63482")
        k = 29475 / (29475 + 63482)
        factor = math.sqrt(k * (1 - k)) / math.sqrt(2 * 0.238574 * (1 - 0.238574))
        self.assertEqual(round(float(rows[0]["beta"]), 4), -0.0641)
        self.assertAlmostEqual(float(rows[0]["beta"]), -0.0829907876223012 * factor, places=15)
        self.assertAlmostEqual(float(rows[0]["standard_error"]), 0.0150918579668724 * factor, places=15)
        self.assertEqual((rows[0]["ci_lower"], rows[0]["ci_upper"]), ("", ""), "the interval is on the OR scale")
        self.assertEqual(record["case_fraction"], k)
        # SE x sqrt(N) is 4.601 against 1/(k(1-k)) = 4.618.
        self.assertAlmostEqual(record["se_sqrt_n_expected"], 1 / (k * (1 - k)))
        self.assertAlmostEqual(record["se_sqrt_n_observed"], 0.0150918579668724 * math.sqrt(29475 + 63482))
        self.assertEqual(record["se_sqrt_n_rows"], 1)

    def test_per_genotype_sd_standardised_also_undoes_the_standardised_phenotype(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      odds_ratio="", ci_lower="0.03", ci_upper="0.07", p_value="1e-6", rsid="rs1", n="",
                      z_score="", HetPVal="")
        # 2,500 cases and 7,500 controls: SE x sqrt(10,000) = 1, as a standardised phenotype gives.
        source = self.write_source([
            dict(common, beta="0.05", standard_error="0.01", effect_allele_frequency="0.5"),
            dict(common, beta="0.05", standard_error="0.01", effect_allele_frequency="NA"),
        ], "standardised.h.tsv.gz")
        record, rows = self.repair(source, "per_genotype_sd_standardised", "2500", "7500")
        factor = 1 / (math.sqrt(0.5) * math.sqrt(0.25 * 0.75))
        for column, value in (("beta", 0.05), ("standard_error", 0.01), ("ci_lower", 0.03), ("ci_upper", 0.07)):
            self.assertAlmostEqual(float(rows[0][column]), value * factor)
        self.assertEqual((rows[1]["beta"], rows[1]["standard_error"]), ("", ""))
        self.assertEqual((record["rows_scaled"], record["rows_blanked_no_frequency"]), (1, 1))
        self.assertEqual((record["case_fraction"], record["se_sqrt_n_expected"]), (0.25, 1.0))
        self.assertAlmostEqual(record["se_sqrt_n_observed"], 1.0)

    def test_the_genotype_sd_guards_refuse_an_se_off_by_more_than_five_percent(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      beta="0.05", odds_ratio="", ci_lower="", ci_upper="", effect_allele_frequency="0.5",
                      p_value="1e-6", rsid="rs1", n="", z_score="", HetPVal="")
        # N = 10,000 and k = 1/4: the standardised guard wants SE 0.01, the LMOR one 0.01/(3/16).
        for repair, se in (("per_genotype_sd_standardised", "0.0106"), ("per_genotype_sd_lmor", "0.05")):
            with self.subTest(repair=repair):
                source = self.write_source([dict(common, standard_error=se)], f"{repair}-guard.h.tsv.gz")
                table = self.write_review([("A1", source, repair, "2500", "7500", "PMID 1", "reviewed")])
                code, error = self.invoke(table, self.dir / f"{repair}-refused")
                self.assertEqual(code, 2)
                self.assertIn("more than 5%", error)
                self.assertFalse((self.dir / f"{repair}-refused" / "A1.h.tsv.gz").exists())
                table = self.write_review([("A1", source, repair, "", "", "PMID 1", "reviewed")])
                code, error = self.invoke(table, self.dir / f"{repair}-no-counts")
                self.assertEqual(code, 2)
                self.assertIn("case and control counts", error)

    def test_revised_counts_do_not_reuse_a_receipt(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="200", z_score="", p_value="0.01", HetPVal="", odds_ratio="",
                      beta="0.25", standard_error="0.1", ci_lower="", ci_upper="", effect_allele_frequency="0.5")
        source = self.write_source([dict(common) for _ in range(4)], "neff-counts.h.tsv.gz")
        out = self.dir / "counts"
        first = self.write_review([("A1", source, "neff_z_to_log_or", "100", "100", "PMID 1", "reviewed")])
        self.assertEqual(self.invoke(first, out), (0, ""))
        # 105/105 gives Neff 210, within the guard's 15% of the 200 the SEs imply.
        revised = self.write_review([("A1", source, "neff_z_to_log_or", "105", "105", "PMID 1", "reviewed")])
        code, error = self.invoke(revised, out)
        self.assertEqual(code, 2)
        self.assertIn("n_cases", error)
        self.assertIn("neff_expected", error)
        # The same fraction from other counts is another review too.
        source = self.write_source([dict(common)], "linear-counts.h.tsv.gz")
        out = self.dir / "linear-counts"
        self.assertEqual(self.invoke(self.write_review(
            [("A1", source, "linear_0_1", "25", "75", "PMID 1", "reviewed")]), out), (0, ""))
        code, error = self.invoke(self.write_review(
            [("A1", source, "linear_0_1", "50", "150", "PMID 1", "reviewed")]), out)
        self.assertEqual(code, 2)
        self.assertIn("n_controls", error)

    def test_a_matching_receipt_is_checked_and_reused_without_repairing_again(self) -> None:
        source = self.write_source([
            dict(beta="0.15", standard_error="0.3", ci_lower="", ci_upper="", effect_allele_frequency="0.2",
                 p_value="0.05", rsid="rs1", n="100", z_score="", chromosome="1", base_pair_location="10",
                 effect_allele="A", other_allele="G"),
        ])
        out = self.dir / "reuse"
        table = self.write_review([("A1", source, "linear_0_1", "25", "75", "PMID 1", "reviewed")])
        self.assertEqual(self.invoke(table, out), (0, ""))
        with unittest.mock.patch.object(source_repair, "stream", side_effect=AssertionError("repaired again")):
            self.assertEqual(self.invoke(table, out), (0, ""))
            with gzip.open(source, "ab") as handle:
                handle.write(b"")  # another member: same text, other bytes
            code, error = self.invoke(table, out)
        self.assertEqual(code, 2)
        self.assertIn("source_sha256", error)

    def test_a_version_5_receipt_of_an_unchanged_repair_is_reused_with_its_version(self) -> None:
        # A copy whose transformation this version does not change is still the review's copy: every
        # identity and checksum check stands, and the receipt keeps the version that made it.
        cases = (("linear_0_1", "25", "75", "5", 0), ("reverse_effects", "", "", "4", 0),
                 ("reverse_swapped_z", "", "", "3", 0), ("beta_in_odds_ratio", "", "", "5", 0),
                 ("per_genotype_sd", "", "", "4", 2))
        for repair, cases_, controls, version, expected in cases:
            with self.subTest(repair=repair, version=version):
                if repair == "reverse_swapped_z":
                    source = self.write_z_source([("-1.250", "11")], ("Zscore", "hm_code"))
                elif repair == "beta_in_odds_ratio":
                    columns = (*(name for name in COLUMNS if name != "beta"), "hm_code")
                    rows = [dict(odds_ratio="0.1959964", standard_error="0.1", p_value="0.05", hm_code="10"),
                            dict(odds_ratio="-0.10", standard_error="0.1", p_value="0.3173105", hm_code="5")]
                    source = self.write_table(columns, [tuple(self.reversal_row(**row).get(name, "") for name in columns)
                                                        for row in rows], f"{repair}.h.tsv.gz")
                else:
                    source = self.write_source([self.reversal_row(beta="0.15", standard_error="0.3", odds_ratio="")],
                                               f"{repair}.h.tsv.gz")
                out = self.dir / f"v-{repair}"
                table = self.write_review([("A1", source, repair, cases_, controls, "PMID 1", "reviewed")])
                self.assertEqual(self.invoke(table, out), (0, ""))
                path = out / "A1.repair.json"
                record = json.loads(path.read_text())
                path.write_text(json.dumps({**record, "repair_tool_version": version}))
                with unittest.mock.patch.object(source_repair, "stream", side_effect=AssertionError("repaired again")):
                    code, error = self.invoke(table, out)
                self.assertEqual(code, expected, error)
                if expected == 0:
                    self.assertEqual(json.loads(path.read_text())["repair_tool_version"], version)
                else:
                    self.assertIn("repair_tool_version", error)

    def test_an_interrupt_cancels_queued_files_and_publishes_nothing(self) -> None:
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="100", z_score="", p_value="0.5", HetPVal="", odds_ratio="",
                      ci_lower="", ci_upper="", effect_allele_frequency="0.5", standard_error="0.02")
        rows = [dict(common, beta=str(index / 1000)) for index in range(2_000)]
        first, second = self.write_source(rows, "B1.h.tsv.gz"), self.write_source(rows, "B2.h.tsv.gz")
        table = self.write_review([
            ("B1", first, "per_genotype_sd", "", "", "PMID 1", "reviewed"),
            ("B2", second, "per_genotype_sd", "", "", "PMID 1", "reviewed"),
        ])
        bands: list[int] = []
        original = source_repair.transform_band

        def interrupted(plan, band, line):
            bands.append(line)
            if len(bands) == 1:
                signal.raise_signal(signal.SIGINT)
                time.sleep(1)
            return original(plan, band, line)

        out = self.dir / "interrupted"
        error = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch.object(source_repair, "transform_band", interrupted))
            stack.enter_context(unittest.mock.patch.object(source_repair, "BAND_BYTES", 4096))
            stack.enter_context(contextlib.redirect_stderr(error))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            code = source_repair.main([str(table), "--out-dir", str(out), "--jobs", "1"])
        self.assertEqual(code, 130)
        self.assertIn("interrupted", error.getvalue())
        self.assertEqual(len(bands), 1, "no band after the interrupt, and the queued file never starts")
        self.assertEqual(sorted(path.name for path in out.iterdir() if not path.name.endswith(".lock")), [])

    @staticmethod
    def group_alive(pgid: int) -> bool:
        """Whether any process is left in a process group: no listing of the host's processes."""
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        return True

    @staticmethod
    def children(pid: int) -> list[int]:
        try:
            return [int(child) for task in Path(f"/proc/{pid}/task").iterdir()
                    for child in (task / "children").read_text().split()]
        except OSError:
            return []

    def readers(self, command: int) -> list[int]:
        """The processes reading files for `command`: those its forkserver forked."""
        def server(pid: int) -> bool:
            try:
                return b"forkserver" in Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                return False

        servers = [pid for pid in self.children(command) if server(pid)]
        return sorted(child for server in servers for child in self.children(server))

    def test_stopping_the_command_stops_every_reader_and_worker_and_leaves_nothing(self) -> None:
        # Several files, each read by a process of its own with band workers of its own. SIGTERM to the
        # command, an interrupt to its group (a terminal's ^C) and a reader killed outright each end the
        # run at once: nothing published, no process left, no staging left.
        common = dict(chromosome="1", base_pair_location="10", effect_allele="A", other_allele="G",
                      rsid="rs1", n="100", z_score="", p_value="0.5", HetPVal="", odds_ratio="",
                      ci_lower="", ci_upper="", effect_allele_frequency="0.25", standard_error="0.02")
        # Each file is one gzip member of 50,000 rows repeated: cheap to write, and far too long to
        # finish before it is stopped, even on two busy cores.
        line = "\t".join(common.get(column, "{}") for column in COLUMNS) + "\n"
        rows = "".join(line.format(f"{row / 1e6:.6f}") for row in range(50_000)).encode()
        body = gzip.compress(("\t".join(COLUMNS) + "\n").encode(), 1) + gzip.compress(rows, 1) * 400
        sources = []
        for index in range(3):
            sources.append(self.dir / f"S{index}.h.tsv.gz")
            sources[-1].write_bytes(body)
        table = self.write_review([(f"S{index}", source, "per_genotype_sd", "", "", "PMID 1", "reviewed")
                                   for index, source in enumerate(sources)])
        for mode in ("sigterm", "sigint", "reader-death"):
            with self.subTest(mode=mode):
                out = self.dir / f"stopped-{mode}"
                command = subprocess.Popen(
                    [sys.executable, "-m", "manifest_generation.source_repair", str(table), "--out-dir", str(out),
                     "--jobs", "8"], start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    # Stopped as soon as two readers are running, staging or still starting.
                    deadline = time.monotonic() + 60
                    while len(readers := self.readers(command.pid)) < 2:
                        if command.poll() is not None:
                            self.fail(f"finished before it could be stopped: {command.communicate()}")
                        self.assertLess(time.monotonic(), deadline, "two files never started")
                        time.sleep(0.02)
                    stopped = time.monotonic()
                    if mode == "sigterm":
                        os.kill(command.pid, signal.SIGTERM)
                    elif mode == "sigint":
                        os.killpg(command.pid, signal.SIGINT)
                    else:
                        killed = readers[0]
                        os.kill(killed, signal.SIGKILL)
                    _, error = command.communicate(timeout=30)
                    self.assertLess(time.monotonic() - stopped, 5, "the run ends promptly")
                    expected = {"sigterm": 143, "sigint": 130, "reader-death": 2}[mode]
                    self.assertEqual(command.returncode, expected, error)
                    if mode == "reader-death":
                        self.assertRegex(error, rf"S[0-2]: its reader \(process {killed}\) was killed by SIGKILL; "
                                                "nothing published")
                    deadline = time.monotonic() + 5
                    while self.group_alive(command.pid) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertFalse(self.group_alive(command.pid), "no reader or band worker is left")
                    self.assertEqual(sorted(path.name for path in out.iterdir() if not path.name.endswith(".lock")), [])
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(command.pid, signal.SIGKILL)
                    command.communicate()


if __name__ == "__main__":
    unittest.main(verbosity=2)
