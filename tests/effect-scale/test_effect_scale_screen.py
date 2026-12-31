"""The effect-scale screen, on files simulated from each model's own SE."""

from __future__ import annotations

import contextlib
import csv
import gzip
import io
import math
import random
import tempfile
import unittest
from pathlib import Path

from manifest_generation import effect_scale_screen as screen
from manifest_generation.providers.ukb_b import build_rescale_table as ukb_b_table

COLUMNS = ("chromosome", "base_pair_location", "effect_allele", "other_allele", "beta",
           "standard_error", "effect_allele_frequency", "p_value")  # fmt: skip


class Screen(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def source(self, sd: float, n: int, *, extra=None, eol="\n", rows=500, ci=False,
               per_genotype=False, frequency=None, write=repr, n_column=None, n_name="n") -> Path:
        """A file whose SEs are those of a trait with this SD, with 3% noise. ``n_column(i)``, when
        given, is row i's ``n``, and its SE is that of a sample of that size."""
        rng = random.Random(1)
        extra = extra or {}
        names = (*COLUMNS, *extra, *(("ci_lower", "ci_upper") if ci else ()), *((n_name,) if n_column else ()))
        path = self.dir / f"{len(list(self.dir.iterdir()))}.h.tsv.gz"
        with gzip.open(path, "wt", newline="") as handle:
            handle.write("\t".join(names) + eol)
            for i in range(rows):
                p = frequency or rng.uniform(0.06, 0.94)
                spread = 1 if per_genotype else math.sqrt(2 * p * (1 - p))
                se = sd / (spread * math.sqrt(n_column(i) if n_column else n)) * rng.gauss(1, 0.03)
                cells = ["1", str(i + 1), "A", "G", "0.01", "NA" if ci else write(se), repr(p), "0.5"]
                cells += [str(v) for v in extra.values()]
                if ci:
                    cells += [repr(math.exp(0.01 - 1.96 * se)), repr(math.exp(0.01 + 1.96 * se))]
                if n_column:
                    cells.append(repr(n_column(i)))
                handle.write("\t".join(cells) + eol)
        return path

    def hits_source(self) -> Path:
        """A linear 0/1 source with 100 shared hits and six far disagreements on each side."""
        rng = random.Random(91)
        path = self.dir / "hits.h.tsv.gz"
        with gzip.open(path, "wt", newline="") as handle:
            handle.write("\t".join(COLUMNS) + "\n")
            for i in range(500):
                frequency = rng.uniform(0.06, 0.94)
                se = math.sqrt(0.05 * 0.95) / math.sqrt(2 * frequency * (1 - frequency) * 100_000)
                handle.write(f"1\t{i + 1}\tA\tG\t1e-8\t{se!r}\t{frequency!r}\t0.5\n")
            for i in range(100):
                frequency = rng.uniform(0.06, 0.94)
                se = math.sqrt(0.05 * 0.95) / math.sqrt(2 * frequency * (1 - frequency) * 100_000)
                handle.write(f"1\t{1000 + i}\tA\tG\t{6 * se!r}\t{se!r}\t{frequency!r}\t1e-10\n")
            for i in range(6):
                frequency = rng.uniform(0.06, 0.94)
                se = math.sqrt(0.05 * 0.95) / math.sqrt(2 * frequency * (1 - frequency) * 100_000)
                handle.write(f"1\t{2000 + i}\tA\tG\t{6 * se!r}\t{se!r}\t{frequency!r}\t0.01\n")
                handle.write(f"1\t{3000 + i}\tA\tG\t{4 * se!r}\t{se!r}\t{frequency!r}\t1e-9\n")
            # These would be disagreements, but one has only a P-derived SE and one is rare.
            handle.write("1\t4000\tA\tG\t0.18\tNA\t0.5\t1e-10\n")
            handle.write("1\t4001\tA\tG\t0.18\t0.03\t0.001\t0.01\n")
        return path

    def verdict(self, path: Path, scale="sd", n=100_000, cases="", controls="", trait="Height", uri=""):
        row = dict(analysis_id="A1", stored_effect_scale=scale, sample_size=str(n), trait=trait,
                   n_cases=str(cases), n_controls=str(controls), trait_uri=uri)  # fmt: skip
        return screen.judge(row, screen.measure(path))

    def case_control(self, sd: float, k=0.05, n=100_000, **kwargs):
        return self.verdict(self.source(sd, n, **kwargs), "log_or", n, int(k * n), int((1 - k) * n))

    def test_log_odds_pass(self) -> None:
        result = self.case_control(1 / math.sqrt(0.05 * 0.95))
        self.assertEqual((result.status, result.likely_scale), ("pass", "log_or"))

    def test_linear_on_01_converts_by_the_case_fraction(self) -> None:
        result = self.case_control(math.sqrt(0.05 * 0.95))
        self.assertEqual((result.status, result.likely_scale), ("convert", "linear_0_1"))
        self.assertAlmostEqual(float(result.multiply_by), 1 / (0.05 * 0.95), places=3)

    def test_linear_and_log_odds_are_told_apart_at_equal_cases_and_controls(self) -> None:
        self.assertEqual(self.case_control(2.0, k=0.5).status, "pass")
        self.assertEqual(self.case_control(0.5, k=0.5).status, "convert")

    def test_standardised_case_control_is_held_not_converted(self) -> None:
        result = self.case_control(1.0)
        self.assertEqual((result.status, result.likely_scale), ("hold", "standardised"))
        self.assertEqual(result.multiply_by, "")

    def test_an_se_too_large_for_log_odds_is_held(self) -> None:
        result = self.case_control(2.5 / math.sqrt(0.05 * 0.95))
        self.assertEqual(result.status, "hold")
        self.assertIn("too large", result.reason)

    def test_case_control_without_counts_is_untested(self) -> None:
        result = self.verdict(self.source(4.6, 100_000), "log_or")
        self.assertEqual(result.status, "untested")

    def test_raw_units_pass_though_the_sd_allows_log_odds(self) -> None:
        self.assertEqual(self.verdict(self.source(4.7, 100_000), trait="Body mass index").status, "pass")

    def test_a_disease_labelled_quantitative_is_held(self) -> None:
        result = self.verdict(self.source(6.6, 100_000), trait="Frozen shoulder")
        self.assertEqual((result.status, result.likely_scale), ("hold", "log_or"))

    def test_the_ontology_term_holds_a_disease_the_name_misses(self) -> None:
        path = self.source(6.6, 100_000)
        uri = "http://purl.obolibrary.org/obo/MONDO_0006763"
        self.assertEqual(self.verdict(path, trait="Adhesive capsulitis").status, "pass")
        self.assertEqual(self.verdict(path, trait="Adhesive capsulitis", uri=uri).status, "hold")

    def test_a_quantity_named_after_a_disease_passes(self) -> None:
        path = self.source(12.0, 100_000)
        self.assertEqual(self.verdict(path, trait="Age of onset of ischemic stroke").status, "pass")

    def test_a_yes_no_trait_on_01_is_held(self) -> None:
        result = self.verdict(self.source(0.21, 100_000), trait="Type 2 diabetes")
        self.assertEqual((result.status, result.likely_scale), ("hold", "linear_0_1"))

    def test_survival_is_held_at_any_sd(self) -> None:
        for sd in (0.6, 3.0):
            result = self.verdict(self.source(sd, 100_000), trait="Overall survival in cancer")
            self.assertEqual((result.status, result.likely_scale), ("hold", "log_hazard"))

    def test_populated_ratio_and_count_columns_are_evidence(self) -> None:
        path = self.source(6.6, 100_000, extra={"N_case": 606, "N_ctrl": 99_394})
        result = self.verdict(path, trait="An unlisted name")
        self.assertEqual((result.status, result.ratio_columns), ("hold", "N_case;N_ctrl"))
        empty = self.source(6.6, 100_000, extra={"odds_ratio": "NA"})
        self.assertEqual(self.verdict(empty, trait="An unlisted name").status, "pass")

    def test_se_is_taken_from_the_confidence_interval(self) -> None:
        self.assertEqual(self.case_control(1 / math.sqrt(0.05 * 0.95), ci=True).status, "pass")

    def test_se_is_taken_from_the_effect_and_p_value(self) -> None:
        rng = random.Random(2)
        path = self.dir / "p.tsv"
        with open(path, "w") as handle:
            handle.write("\t".join(COLUMNS) + "\n")
            for i in range(2000):
                p = rng.uniform(0.06, 0.94)
                se = 4.6 / math.sqrt(2 * p * (1 - p) * 100_000)
                z = rng.gauss(0, 1)
                p_value = 2 * screen.NORMAL.cdf(-abs(z))
                handle.write(f"1\t{i}\tA\tG\t{z * se!r}\tNA\t{p!r}\t{p_value!r}\n")
        result = self.verdict(path, "log_or", 100_000, 5_000, 95_000)
        self.assertEqual(result.status, "pass")
        self.assertAlmostEqual(float(result.implied_sd), 4.6, places=2)

    def test_effects_per_genotype_sd_are_held_whatever_the_declared_scale(self) -> None:
        path = self.source(1.0, 100_000, per_genotype=True)
        for verdict in (self.verdict(path), self.verdict(path, "log_or", 100_000, 5_000, 95_000)):
            self.assertEqual((verdict.status, verdict.likely_scale), ("hold", "per_genotype_sd"))
            self.assertAlmostEqual(float(verdict.se_slope), 0, delta=0.05)

    def test_per_genotype_sd_is_not_mistaken_for_linear_on_01(self) -> None:
        """At 34% cases its implied SD, about 0.6 of 1, is near sqrt(k(1-k)) (stores#643)."""
        k = 0.34
        linear = self.case_control(math.sqrt(k * (1 - k)), k=k)
        self.assertEqual(linear.status, "convert")
        flat = self.case_control(math.sqrt(k * (1 - k)) / 0.6, k=k, per_genotype=True)
        self.assertEqual((flat.status, flat.likely_scale), ("hold", "per_genotype_sd"))

    def test_per_allele_effects_have_a_slope_of_minus_one(self) -> None:
        self.assertAlmostEqual(float(self.verdict(self.source(1, 100_000)).se_slope), -1, delta=0.1)

    def test_an_se_rounded_to_a_few_values_is_held(self) -> None:
        """Prins 2017 writes SEs near 0.01 to two decimals (stores#643)."""
        rounded = self.verdict(self.source(1, 9_700, write=lambda se: f"{se:.2f}"))
        self.assertEqual((rounded.status, rounded.likely_scale), ("hold", "unknown"))
        self.assertIn("rounded", rounded.reason)
        fine = self.verdict(self.source(1, 9_700, write=lambda se: f"{se:.4f}"))
        self.assertEqual(fine.status, "pass")

    def test_an_se_that_varies_without_the_frequency_suggests_no_scale(self) -> None:
        rng = random.Random(3)
        wild = self.source(1, 100_000, per_genotype=True, write=lambda se: repr(se * rng.uniform(0.2, 5)))
        result = self.verdict(wild)
        self.assertEqual((result.status, result.likely_scale), ("hold", "unknown"))
        self.assertIn("varies otherwise", result.reason)

    def test_one_placeholder_frequency_shows_no_slope(self) -> None:
        result = self.verdict(self.source(1, 100_000, frequency=0.5))
        self.assertEqual((result.status, result.se_slope), ("pass", ""))

    def test_a_z_score_alone_is_untested(self) -> None:
        path = self.dir / "z.tsv"
        path.write_text(
            "effect_allele_frequency\tp_value\tstandard_error\tz_score\n" + "0.3\t0.1\tNA\t1.64\n" * 500
        )
        self.assertEqual(self.verdict(path).status, "untested")

    def test_carriage_returns_do_not_hide_the_last_column(self) -> None:
        path = self.source(6.6, 100_000, extra={"odds_ratio": 1.1}, eol="\r\n")
        self.assertEqual(self.verdict(path, trait="An unlisted name").ratio_columns, "odds_ratio")

    def test_nothing_to_measure_is_untested_never_a_pass(self) -> None:
        self.assertEqual(self.verdict(self.source(1, 100_000, rows=20)).status, "untested")
        self.assertEqual(self.verdict(self.source(1, 100_000), n=0).status, "untested")

    def test_hits_disagreement_counts_both_sides_without_hiding_the_scale_conversion(self) -> None:
        path = self.hits_source()
        row = dict(analysis_id="A1", source_file=str(path), stored_effect_scale="log_or",
                   sample_size="100000", n_cases="5000", n_controls="95000", trait="Height")
        result = screen.screen(row)
        self.assertEqual((result.scale_status, result.hits_status, result.status), ("convert", "hold", "hold"))
        self.assertEqual(result.likely_scale, "linear_0_1")
        self.assertNotEqual(result.multiply_by, "")
        self.assertEqual(result.hits_comparable_rows, 612)
        self.assertEqual((result.hits_beta_se, result.hits_p, result.hits_both), (106, 106, 100))
        self.assertEqual((result.hits_disagree_beta_se, result.hits_disagree_p), (6, 6))
        self.assertIn("beta/SE only", result.reason)
        self.assertIn("P only", result.reason)
        self.assertIn("linear model", result.reason)

    def test_rounded_se_is_held_by_its_scale_and_by_false_hits(self) -> None:
        path = self.source(1, 9_700, write=lambda se: f"{se:.2f}")
        with gzip.open(path, "at") as handle:
            for i in range(100):
                handle.write(f"1\t{1000 + i}\tA\tG\t0.06\t0.01\t0.5\t1e-10\n")
            for i in range(6):
                handle.write(f"1\t{2000 + i}\tA\tG\t0.06\t0.01\t0.5\t0.01\n")
        row = dict(analysis_id="A1", source_file=str(path), stored_effect_scale="sd",
                   sample_size="9700", n_cases="", n_controls="", trait="Height")
        result = screen.screen(row)
        self.assertEqual((result.scale_status, result.hits_status, result.status), ("hold", "hold", "hold"))
        self.assertIn("rounded", result.reason)
        self.assertEqual((result.hits_beta_se, result.hits_p, result.hits_disagree_beta_se), (106, 100, 6))
        reviewed = screen.apply_decision(result, dict(scale="sd", source="PMID 1", reason="paper checked"))
        self.assertEqual((reviewed.scale_status, reviewed.hits_status, reviewed.status), ("pass", "hold", "hold"))
        self.assertIn("paper checked", reviewed.reason)
        self.assertIn("beta/SE only", reviewed.reason)

    def test_each_verdict_is_bound_to_the_sha256_of_the_bytes_it_read(self) -> None:
        """Generation admits a new Analysis on a pass only for the file screened (ADR 0046 §9)."""
        import hashlib

        path = self.hits_source()
        row = dict(analysis_id="A1", source_file=str(path), stored_effect_scale="log_or",
                   sample_size="100000", n_cases="5000", n_controls="95000", trait="Height")
        result = screen.screen(row)
        self.assertEqual(result.checksum, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(screen.apply_decision(result, dict(scale="log_or", source="PMID 1", reason="r")).checksum,
                         result.checksum)
        out = path.with_name("screen.tsv")
        roster = path.with_name("roster.tsv")
        roster.write_text("\t".join(row) + "\n" + "\t".join(row.values()) + "\n", encoding="utf-8")
        self.assertEqual(screen.main([str(roster), "--out", str(out), "--jobs", "1"]), 0)
        with out.open(encoding="utf-8") as handle:
            written = next(csv.DictReader(handle, delimiter="\t"))
        self.assertEqual(written["checksum"], result.checksum)

    # -- the file's n against the recorded total (#647) ------------------------------------

    def screened(self, path: Path, scale="sd", n=100_000, cases="", controls="", **extra) -> screen.Screened:
        """The single read's verdict, as ``effect-scale-screen`` gives it."""
        row = dict(analysis_id="A1", source_file=str(path), stored_effect_scale=scale, sample_size=str(n),
                   n_cases=str(cases), n_controls=str(controls), trait="Height", **extra)
        return screen.screen(row)

    def test_a_file_n_far_from_the_recorded_total_is_flagged_with_the_sd_under_each(self) -> None:
        """ieu-a-1041 to 1048: the MZ twin studies record 30,717 people where the file counts about 13,150 pairs."""
        path = self.source(1.0, 13_150, n_column=lambda i: 13_150 - (i % 7) * 900)
        result = self.screened(path, n=30_717)
        self.assertEqual(result.n_status, "flag")
        self.assertEqual(float(result.n_max), 13_150)
        self.assertAlmostEqual(float(result.implied_sd), math.sqrt(30_717 / float(result.n_typical)), delta=0.05)
        self.assertAlmostEqual(float(result.implied_sd_file_n), 1.0, delta=0.03)
        self.assertIn("the file's largest n, 13150, is below the recorded total 30717", result.n_reason)
        # The scale verdict is the scale's alone: the n check is a third verdict beside it.
        self.assertEqual(result.measured_status, "pass")

    def test_the_check_names_the_n_under_which_the_sd_fits_the_declared_scale(self) -> None:
        """A mismatch alone does not say which side is wrong: Loh's BOLT studies record the effective N
        their SEs fit, beside a larger file n (#647). ``n_fits`` names the side whose SD fits the
        declared scale (1 for SD units, within 5%), and ``unclear`` where neither or both do."""
        mz = self.source(1.0, 13_150, n_column=lambda i: 13_150)
        self.assertEqual(self.screened(mz, n=30_717).n_fits, "file")
        bolt = self.source(1.0, 300_000, extra={"n": 459_000})
        result = self.screened(bolt, n=300_000)
        self.assertEqual((result.n_status, result.n_fits), ("flag", "recorded"))
        self.assertIn("the recorded total gives an SD that fits the declared scale", result.n_reason)
        raw = self.source(12.0, 6000, extra={"n": 6800})
        self.assertEqual(self.screened(raw, n=6000).n_fits, "unclear")

    def test_a_file_n_that_is_the_case_count_is_flagged(self) -> None:
        """ieu-a-26: its n is the 12,171 cases' (less a part), never the 69,033 people."""
        k = 0.05
        path = self.source(1 / math.sqrt(k * (1 - k)), 100_000, n_column=lambda i: 5000 - (i % 3))
        result = self.screened(path, "log_or", 100_000, 5000, 95_000)
        self.assertEqual(result.n_status, "flag")
        self.assertIn("is the case count 5000", result.n_reason)

    def test_one_n_that_fits_the_ses_worse_than_the_total_is_flagged(self) -> None:
        """ieu-a-1166: one n, 21,695, for an iCOGS analysis of 50,225 whose SEs fit its total. Here the
        value is within the tolerance, so only its fit to the SEs flags it."""
        k = 0.15
        path = self.source(1 / math.sqrt(k * (1 - k)), 50_225, extra={"n": 48_500})
        result = self.screened(path, "log_or", 50_225, 7533, 42_692)
        self.assertEqual(result.n_status, "flag")
        self.assertIn("one value, 48500, which fits the SEs worse than the recorded total", result.n_reason)
        # One value that fits them better is the file's own count; one within 2% of the total is noise.
        path = self.source(1 / math.sqrt(k * (1 - k)), 48_500, extra={"n": 48_500}, rows=501)
        self.assertEqual(self.screened(path, "log_or", 50_225, 7533, 42_692).n_status, "pass")
        path = self.source(1 / math.sqrt(k * (1 - k)), 50_225, extra={"n": 50_430}, rows=502)
        self.assertEqual(self.screened(path, "log_or", 50_225, 7533, 42_692).n_status, "pass")

    def test_a_file_n_that_matches_the_total_passes_and_none_is_untested(self) -> None:
        path = self.source(1.0, 100_000, n_column=lambda i: 100_000 - (i % 5) * 4000)
        result = self.screened(path, n=100_000)
        self.assertEqual((result.n_status, result.n_reason), ("pass", ""))
        self.assertAlmostEqual(float(result.implied_sd_file_n), 1.0, delta=0.05)
        # A meta-analysis whose few variants from extra cohorts reach twice the total, as GCST002216's
        # Metabochip rows do, is typical where it counts: its largest n alone is no fault.
        path = self.source(1.0, 100_000, n_column=lambda i: 200_000 if i % 50 == 0 else 100_000 - (i % 5) * 1000)
        self.assertEqual(self.screened(path, n=100_000).n_status, "pass")
        # Its typical n above the total is.
        path = self.source(1.0, 100_000, n_column=lambda i: 108_000 - (i % 5) * 500)
        result = self.screened(path, n=100_000)
        self.assertEqual(result.n_status, "flag")
        self.assertIn("typical n, 107000, is above the recorded total 100000", result.n_reason)
        result = self.screened(self.source(1.0, 100_000), n=100_000)
        self.assertEqual((result.n_status, result.n_max, result.implied_sd_file_n), ("untested", "", ""))
        self.assertIn("no n column", result.n_reason)

    def test_the_n_column_is_found_by_the_engines_own_header_rules(self) -> None:
        """GCST90257018 writes ``N``, which the engine reads as the per-variant N; the screen called
        it untested, and its typical N 7% above the total was never seen (#647 review)."""
        path = self.source(1.0, 370, n_column=lambda i: 370, n_name="N")
        result = self.screened(path, n=345)
        self.assertEqual((result.n_status, float(result.n_typical)), ("flag", 370))
        # Two spellings of it are refused, as the engine refuses them.
        both = self.source(1.0, 370, n_column=lambda i: 370, extra={"n": 370}, n_name="N")
        with self.assertRaisesRegex(screen.ScreenError, "sample-size column"):
            self.screened(both, n=345)
        # The rule is the engine's: mirrored, not imported, and held to it here.
        from opengwasdb.readers import resolve_sample_size_column

        for header in (["beta", "n"], ["beta", "N"], ["beta", " N "], ["beta", "n_cases"], ["beta"],
                       ["sample_size"], ["n", "N"], ["n", " n"]):
            with self.subTest(header=header):
                try:
                    engine = resolve_sample_size_column(header)
                except ValueError:
                    engine = "refused"
                try:
                    mine = screen.sample_size_column(header)
                except screen.ScreenError:
                    mine = "refused"
                self.assertEqual(mine, engine)

    def test_the_typical_n_is_measured_where_no_row_gives_sd_evidence(self) -> None:
        """GCST90809456 has no usable frequencies, so no SD evidence: its typical n of 32,469 against
        a total of 30,820 (+5.35%) went unmeasured and the file passed (#647 review)."""
        path = self.source(1.0, 32_469, frequency=0.001, n_column=lambda i: 32_469 - (i % 3))
        result = self.screened(path, n=30_820)
        self.assertEqual(result.implied_sd_file_n, "")
        self.assertEqual((result.n_status, float(result.n_typical)), ("flag", 32_468))
        self.assertIn("typical n, 32468, is above the recorded total 30820", result.n_reason)

    def test_joint_2df_and_no_comparable_rows_are_not_hit_test_passes(self) -> None:
        joint = dict(analysis_id="A1", source_file=str(self.hits_source()), stored_effect_scale="log_or",
                     sample_size="100000", n_cases="5000", n_controls="95000", trait="Height",
                     p_value_test="joint_2df")
        result = screen.screen(joint)
        self.assertEqual((result.scale_status, result.hits_status, result.status), ("convert", "skipped", "convert"))
        self.assertIsNone(result.hits_comparable_rows)
        quiet = self.verdict(self.source(1, 100_000))
        combined = screen.with_hits(quiet, screen.HitsEvidence())
        self.assertEqual((combined.scale_status, combined.hits_status, combined.status),
                         ("pass", "untested", "pass"))

    # -- the command ------------------------------------------------------------------

    def run_main(self, rows, decisions=None, hits_decisions=None):
        def table(name, columns, body):
            with open(self.dir / name, "w", newline="") as handle:
                writer = csv.writer(handle, delimiter="\t")
                writer.writerows([columns, *body])
            return str(self.dir / name)

        argv = [table("in.tsv", ("analysis_id", "source_file", "trait", "stored_effect_scale",
                                 "sample_size", "n_cases", "n_controls"), rows),
                "--out", str(self.dir / "out.tsv"), "--jobs", "1"]  # fmt: skip
        if decisions is not None:
            argv += ["--decisions", table("d.tsv", ("analysis_id", "scale", "source", "reason"), decisions)]
        if hits_decisions is not None:
            argv += ["--hits-decisions", table("hd.tsv", ("analysis_id", "source", "reason"), hits_decisions)]
        error = io.StringIO()
        with contextlib.redirect_stderr(error), contextlib.redirect_stdout(io.StringIO()):
            code = screen.main(argv)
        if code:
            return code, error.getvalue()
        with open(self.dir / "out.tsv", newline="") as handle:
            return code, {row["analysis_id"]: row for row in csv.DictReader(handle, delimiter="\t")}

    def test_a_reviewed_hits_decision_settles_hits_without_changing_the_scale(self) -> None:
        row = ("A1", str(self.hits_source()), "Height", "log_or", 100_000, 5_000, 95_000)
        self.assertEqual(self.run_main([row])[1]["A1"]["status"], "hold")
        code, out = self.run_main([row], hits_decisions=[("A1", "PMID 1", "paper uses the P-based test")])
        self.assertEqual(code, 0)
        result = out["A1"]
        self.assertEqual((result["scale_status"], result["hits_status"], result["status"]),
                         ("convert", "pass", "convert"))
        self.assertEqual(result["likely_scale"], "linear_0_1")
        self.assertEqual((result["hits_disagree_beta_se"], result["hits_disagree_p"]), ("6", "6"))
        self.assertIn("paper uses the P-based test", result["reason"])

    def test_a_reviewed_decision_settles_a_held_analysis(self) -> None:
        held = ("A1", str(self.source(6.6, 100_000)), "Frozen shoulder", "sd", 100_000, "", "")
        self.assertEqual(self.run_main([held])[1]["A1"]["status"], "hold")
        code, out = self.run_main([held], [("A1", "log_or", "PMID 1", "logistic regression")])
        self.assertEqual((out["A1"]["status"], out["A1"]["likely_scale"]), ("pass", "log_or"))
        self.assertIn("PMID 1", out["A1"]["reason"])

    def test_a_reviewed_per_genotype_study_converts_variant_by_variant(self) -> None:
        row = ("A1", str(self.source(1, 100_000, per_genotype=True)), "Height", "sd", 100_000, "", "")
        _code, out = self.run_main([row], [("A1", "per_genotype_sd", "PMID 1", "standardised genotypes")])
        self.assertEqual((out["A1"]["status"], out["A1"]["multiply_by"]), ("convert", "1/sqrt(2p(1-p))"))

    def test_bad_decisions_are_refused(self) -> None:
        row = ("A1", str(self.source(6.6, 100_000)), "Frozen shoulder", "sd", 100_000, "", "")
        for decision, message in (
            (("A1", "log_or", "", "why"), "a source"),
            (("A1", "odds", "PMID 1", "why"), "a scale"),
            (("A1", "linear_0_1", "PMID 1", "why"), "case and control counts"),
            (("B9", "log_or", "PMID 1", "why"), "not screened"),
        ):
            code, error = self.run_main([row], [decision])
            self.assertEqual(code, 2)
            self.assertIn(message, error)


class OgsNineRescaleTable(unittest.TestCase):
    """OGS-00009's reviewed table (#643) is rebuilt from committed files alone, in the codes the model saw."""

    def setUp(self) -> None:
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def unit(self, analysis_id: str) -> str:
        rows = ukb_b_table.read(ukb_b_table.HERE / "rescale-ogs-00009.tsv")
        return next(r["source_unit"] for r in rows if r["analysis_id"] == analysis_id)

    def test_the_committed_tables_are_rebuilt_from_committed_files_alone(self) -> None:
        ukb_b_table.main(["--out", str(self.out)])
        for name in ("rescale-ogs-00009.tsv", "unchanged-ogs-00009.tsv", "recoded-ogs-00009.tsv"):
            with self.subTest(table=name):
                self.assertEqual((self.out / name).read_bytes(), (ukb_b_table.HERE / name).read_bytes())

    def test_a_trait_missing_from_the_evidence_is_refused_before_anything_is_written(self) -> None:
        inputs = self.out / "inputs"
        inputs.mkdir()
        for name in (ukb_b_table.FIELDS, ukb_b_table.PHESANT):
            (inputs / name).write_bytes((ukb_b_table.HERE / name).read_bytes())
        lines = (ukb_b_table.HERE / ukb_b_table.TRAITS).read_text().splitlines(keepends=True)
        (inputs / ukb_b_table.TRAITS).write_text("".join(line for line in lines if not line.startswith("ukb-b-10011\t")))
        written = self.out / "written"
        written.mkdir()
        with self.assertRaisesRegex(ukb_b_table.TableError, r"absent \['ukb-b-10011'\]"):
            ukb_b_table.main(["--inputs", str(inputs), "--out", str(written)])
        self.assertEqual(list(written.iterdir()), [])

    def test_codes_phesant_reordered_are_labelled_as_modelled(self) -> None:
        # Facial ageing: the Showcase codes "older" 2 and "about your age" 3; PHESANT orders 1|3|2.
        self.assertEqual(self.unit("ukb-b-2148"), "ordered category code as modelled (1 Younger than you are, "
                                                  "2 About your age, 3 Older than you are)")
        # Fractured heel: PHESANT orders 0|2|1, so "unsure" sits between no and yes.
        self.assertEqual(self.unit("ukb-b-18389"), "ordered category code as modelled (1 No, 2 Unsure, 3 Yes)")

    def test_the_dietary_questionnaires_counts_start_at_none(self) -> None:
        rule = {"ordering": "555|1|2|3|400", "reassignments": "", "default_value": "0",
                "default_related_field": "20082"}
        codes = {"1": "1", "2": "2", "3": "3", "400": "4+", "555": "half"}
        self.assertEqual(ukb_b_table.modelled_codes(codes, rule),
                         {0.0: ["none"], 1.0: ["half"], 2.0: ["1"], 3.0: ["2"], 4.0: ["3"], 5.0: ["4+"]})

    def test_what_cannot_be_established_is_a_bare_ordered_category_code(self) -> None:
        field = {"value_type": "Categorical single", "units": "", "encoding_id": "9", "title": "x",
                 "coding": "1=a; 2=b; 3=c"}
        for name, rule in {"no PHESANT rule": None,
                           "an ordering naming a code the Showcase lacks": {"ordering": "1|2|4"},
                           "a default for another field": {"default_value": "0", "default_related_field": "31"},
                           "a reassigned code below 0": {"reassignments": "-10=0"}}.items():
            with self.subTest(rule=name):
                rules = {} if rule is None else {"9": rule}
                self.assertEqual(ukb_b_table.source_unit(field, rules), ("ordered category code", False))
        merged = ukb_b_table.source_unit(field, {"9": {"reassignments": "3=2"}})
        self.assertEqual(merged, ("ordered category code as modelled (1 a, 2 b or c)", True))


if __name__ == "__main__":
    unittest.main()
