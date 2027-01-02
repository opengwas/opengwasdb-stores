#!/usr/bin/env python3
"""The shared region filter: a release's region policy applied to one source file (#300).

Acquisition filters each file of a region-filtered release to the region policy
its release config declares, and always keeps the QC-panel positions, so
Analysis Resolution can still measure ancestry and phenotype SD. The policy is
the one the R ``gwas-ssf-ragged`` generator applied: a cis flank around the
Analysis's target (``cis_and_signals``), a flank around every significant
hit outside it, and suggestive leads at least a minimum distance apart. The
filter keeps whole source rows, verbatim.

Every expected row here is worked out by hand from the fixture positions.

Run from the repository root:
    python3 tests/region-filter/test_region_filter.py
"""

from __future__ import annotations

import csv
import gzip
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from manifest_generation import REPO_ROOT
from manifest_generation.region_filter import (
    ASSOCIATION_COVERAGES,
    QcPanel,
    Region,
    RegionFilterError,
    RegionPolicy,
    TargetSpan,
    canonical_association_coverage,
    filter_file,
    load_qc_panel,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
QC_PANEL = REPO_ROOT / "resources/reference-resources/qc-panel-hg38/qc_panel.tsv"

HEADER = (
    "chromosome", "base_pair_location", "effect_allele", "other_allele", "beta",
    "standard_error", "effect_allele_frequency", "p_value", "variant_id", "rsid",
)

SIGNALS_ONLY = RegionPolicy(
    region_policy_id="sig-trans-1mb_suggestive-leads",
    association_coverage="signals_only",
    trans_flank_bp=1_000_000,
    significant_p=5e-8,
    suggestive_p=1e-5,
    suggestive_lead_min_distance_bp=100_000,
)
CIS_PLUS_SIGNALS = RegionPolicy(
    region_policy_id="cis-1mb_sig-trans-1mb_suggestive-leads",
    association_coverage="cis_and_signals",
    trans_flank_bp=1_000_000,
    significant_p=5e-8,
    suggestive_p=1e-5,
    suggestive_lead_min_distance_bp=100_000,
    cis_flank_bp=1_000_000,
)
NO_PANEL = QcPanel(resource_id="fixture-panel", sha256="0" * 64, positions=frozenset())


def row(chromosome: str, position: int, p_value: str, rsid: str = "") -> str:
    rsid = rsid or f"rs{chromosome}_{position}"
    return "\t".join((chromosome, str(position), "A", "G", "0.1", "0.02", "0.3", p_value, rsid, rsid))


class FilterCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_filter(self, rows, policy=SIGNALS_ONLY, panel=NO_PANEL, target=None):
        source = self.tmp / "source.h.tsv.gz"
        with gzip.open(source, "wt", encoding="utf-8") as fh:
            fh.write("\t".join(HEADER) + "\n" + "".join(line + "\n" for line in rows))
        destination = self.tmp / "filtered.tsv.gz"
        summary = filter_file(source, destination, policy, panel, target=target)
        with gzip.open(destination, "rt", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "\t".join(HEADER))
        return summary, lines[1:]

    def kept(self, lines) -> list[tuple[str, int]]:
        return [(line.split("\t")[0], int(line.split("\t")[1])) for line in lines]


class RegionFilterTest(FilterCase):
    def test_the_cis_flank_keeps_every_row_within_the_flank_of_the_target(self) -> None:
        # Target chr2:3,000,000-3,050,000, flank 1 Mb: chr2:2,000,000-4,050,000, ends included.
        rows = [
            row("2", 1_999_999, "0.5"),
            row("2", 2_000_000, "0.5"),
            row("2", 3_020_000, "0.9"),
            row("2", 4_050_000, "0.5"),
            row("2", 4_050_001, "0.5"),
            row("3", 3_020_000, "0.5"),
        ]
        summary, lines = self.run_filter(
            rows, CIS_PLUS_SIGNALS, target=TargetSpan("2", 3_000_000, 3_050_000)
        )
        self.assertEqual(self.kept(lines), [("2", 2_000_000), ("2", 3_020_000), ("2", 4_050_000)])
        self.assertEqual((summary.input_rows, summary.retained_rows, summary.cis_rows), (6, 3, 3))
        self.assertEqual(summary.regions, (Region("cis", "2", 2_000_000, 4_050_000, 3),))
        # Kept rows are the source's own lines, byte for byte.
        self.assertEqual(lines[1], rows[2])

    def test_a_significant_hit_keeps_its_trans_flank(self) -> None:
        # Hit chr1:5,000,000 at p 1e-9, flank 1 Mb: chr1:4,000,000-6,000,000, ends included.
        # p exactly 5e-8 is significant (<=).
        rows = [
            row("1", 3_999_999, "0.5"),
            row("1", 4_000_000, "0.5"),
            row("1", 5_000_000, "1e-9"),
            row("1", 6_000_000, "0.5"),
            row("1", 6_000_001, "0.5"),
            row("7", 20_000_000, "5e-8"),
            row("7", 20_999_999, "0.5"),
            row("7", 21_000_001, "0.5"),
        ]
        summary, lines = self.run_filter(rows)
        self.assertEqual(
            self.kept(lines),
            [("1", 4_000_000), ("1", 5_000_000), ("1", 6_000_000), ("7", 20_000_000), ("7", 20_999_999)],
        )
        self.assertEqual(
            (summary.significant_trans_regions, summary.significant_trans_rows, summary.retained_rows),
            (2, 5, 5),
        )
        # R's plan: one region per merged range, in chromosome-then-start order
        # (chromosomes sorted as text), with the rows it kept.
        self.assertEqual(
            summary.regions,
            (Region("significant_trans", "1", 4_000_000, 6_000_000, 3),
             Region("significant_trans", "7", 19_000_000, 21_000_000, 2)),
        )

    def test_a_significant_hit_inside_the_cis_window_opens_no_trans_flank(self) -> None:
        # Target chr2:3,000,000-3,000,100 with a 1 Mb cis flank: 2,000,000-4,000,100.
        # The hit at 3,900,000 is cis, so 4,000,101-4,900,000 is not kept.
        rows = [row("2", 3_900_000, "1e-20"), row("2", 4_500_000, "0.5")]
        summary, lines = self.run_filter(
            rows, CIS_PLUS_SIGNALS, target=TargetSpan("2", 3_000_000, 3_000_100)
        )
        self.assertEqual(self.kept(lines), [("2", 3_900_000)])
        self.assertEqual((summary.cis_rows, summary.significant_trans_regions), (1, 0))

    def test_suggestive_leads_are_the_strongest_rows_at_least_the_minimum_distance_apart(self) -> None:
        # chr4, strongest first: 300,000 (1e-7) is a lead; 380,000 (2e-7) is 80 kb
        # from it, so not; 200,000 (3e-6) is exactly 100 kb away, which is not
        # more than the minimum, so not; 500,000 and 500,500 tie at 4e-6 and the
        # earlier row wins; 700,000 (1.1e-5) is above the suggestive threshold.
        # chr9: 2,500,000 (6e-8) is suggestive but inside the flank of the
        # significant hit at 2,000,000, so it is a trans row, not a lead.
        rows = [
            row("4", 200_000, "3e-6"),
            row("4", 300_000, "1e-7"),
            row("4", 380_000, "2e-7"),
            row("4", 500_500, "4e-6", rsid="rs_first_tie"),
            row("4", 500_000, "4e-6", rsid="rs_second_tie"),
            row("4", 700_000, "1.1e-5"),
            row("9", 2_000_000, "1e-10"),
            row("9", 2_500_000, "6e-8"),
        ]
        summary, lines = self.run_filter(rows)
        self.assertEqual(
            self.kept(lines),
            [("4", 300_000), ("4", 500_500), ("9", 2_000_000), ("9", 2_500_000)],
        )
        self.assertEqual((summary.suggestive_leads, summary.significant_trans_rows), (2, 2))
        # Each lead is a one-base region in file order, named by its variant_id.
        self.assertEqual(
            summary.regions,
            (Region("significant_trans", "9", 1_000_000, 3_000_000, 2),
             Region("suggestive_trans", "4", 300_000, 300_000, 1, "rs4_300000"),
             Region("suggestive_trans", "4", 500_500, 500_500, 1, "rs_first_tie")),
        )

    def test_qc_panel_positions_are_kept_whatever_their_p_value(self) -> None:
        # The panel names chr1:15,903 and chr22:500; the source spells chr1 as
        # "chr1". Nothing here is a signal, so the panel alone keeps rows.
        panel = QcPanel("qc-panel-hg38", "f" * 64, frozenset({("1", 15_903), ("22", 500)}))
        rows = [
            row("chr1", 15_903, "0.99"),
            row("chr1", 15_904, "0.99"),
            row("22", 500, "0.4"),
            row("21", 500, "0.4"),
        ]
        summary, lines = self.run_filter(rows, panel=panel)
        self.assertEqual(self.kept(lines), [("chr1", 15_903), ("22", 500)])
        self.assertEqual((summary.qc_panel_rows, summary.retained_rows), (2, 2))
        # One region per chromosome, spanning the panel rows kept, in file order.
        self.assertEqual(
            summary.regions,
            (Region("qc_panel", "1", 15_903, 15_903, 1), Region("qc_panel", "22", 500, 500, 1)),
        )

    def test_trans_flanks_merge_when_they_overlap_or_touch(self) -> None:
        # Flanks of 1 Mb. chr5: hits 1,500,000 apart overlap -> one region.
        # chr6: hits 2,000,000 apart touch (the second starts where the first
        # ends) -> one region. chr8: hits 2,000,002 apart leave a one-base gap
        # at 4,000,001 -> two regions, and the gap row is not kept. chr10: hits
        # 2,000,001 apart give adjacent flanks, which R counts as two regions
        # (it merges only a span starting at or before the current end).
        rows = [
            row("5", 3_000_000, "1e-9"),
            row("5", 4_500_000, "1e-9"),
            row("6", 3_000_000, "1e-9"),
            row("6", 5_000_000, "1e-9"),
            row("8", 3_000_000, "1e-9"),
            row("8", 4_000_000, "0.5"),
            row("8", 4_000_001, "0.5"),
            row("8", 5_000_002, "1e-9"),
            row("10", 3_000_000, "1e-9"),
            row("10", 5_000_001, "1e-9"),
        ]
        summary, lines = self.run_filter(rows)
        self.assertEqual(summary.significant_trans_regions, 6)
        self.assertNotIn(("8", 4_000_001), self.kept(lines))
        self.assertEqual(summary.retained_rows, 9)

    def test_the_filter_keeps_exactly_the_rows_r_kept_from_a_chen_original(self) -> None:
        """Parity with the R ``gwas-ssf-ragged`` filter on real source rows.

        The fixture is 54 verbatim rows of chromosome 11 of GCST90199622's
        harmonised original (Chen 2023, OGS-00006): every row with
        ``p_value <= 1e-5`` -- one significant hit, and suggestive rows with
        tied p-values 6 to 21 kb apart -- so its regions are the full file's,
        plus 10 rows R kept, 10 it dropped and 6 at QC-panel positions.
        ``r_kept.tsv`` is the 35 of them in R's filtered file for that
        Analysis, whose sha256 is the one OGS-00006's ``filter_summary.tsv``
        recorded (/data/opengwasdb/raw/ebi-chen-10/filtered/).
        """
        fixture = FIXTURES / "chen-GCST90199622-chr11"
        panel = load_qc_panel(QC_PANEL, "qc-panel-hg38")
        destination = self.tmp / "GCST90199622.filtered.tsv.gz"
        summary = filter_file(fixture / "source.h.tsv.gz", destination, SIGNALS_ONLY, panel)
        with gzip.open(destination, "rt", encoding="utf-8") as fh:
            ours = list(csv.DictReader(fh, delimiter="\t"))
        with (fixture / "r_kept.tsv").open(encoding="utf-8") as fh:
            r_kept = list(csv.DictReader(fh, delimiter="\t"))

        def keys(rows):
            return [
                (row["chromosome"], int(row["base_pair_location"]), row["effect_allele"],
                 row["other_allele"], row["rsid"])
                for row in rows
            ]

        self.assertEqual(len(r_kept), 35)
        self.assertEqual(keys(ours), keys(r_kept))
        self.assertEqual(summary.retained_rows, 35)
        # Its plan: chromosome 11's trans range and 18 leads in OGS-00006's
        # sparse_regions.tsv (r_regions.tsv). The fixture holds every signal row
        # of the chromosome, so the ranges and leads are the full file's; only
        # the counts of rows kept depend on which other rows it holds.
        with (fixture / "r_regions.tsv").open(encoding="utf-8") as fh:
            r_regions = [
                (row["region_kind"], row["chromosome"], int(row["start"]), int(row["end"]),
                 row["lead_variant_id"].strip('"'))
                for row in csv.DictReader(fh, delimiter="\t")
            ]
        self.assertEqual(len(r_regions), 19)
        self.assertEqual(
            [(r.kind, r.chromosome, r.start, r.end, r.lead_variant_id) for r in summary.regions
             if r.kind != "qc_panel"],
            r_regions,
        )

    def test_rows_without_a_position_or_p_value_are_dropped(self) -> None:
        panel = QcPanel("qc-panel-hg38", "f" * 64, frozenset({("1", 100)}))
        rows = [row("1", 100, "NA"), row("1", 100, ""), row("1", 100, "0.5")]
        summary, lines = self.run_filter(rows, panel=panel)
        self.assertEqual((summary.input_rows, lines), (1, [rows[2]]))


class SuggestiveRangeTest(FilterCase):
    """A policy that also keeps the flanks of common suggestive rows."""

    POLICY = replace(SIGNALS_ONLY, suggestive_flank_bp=1_000_000, suggestive_min_maf=0.01)

    def at(self, chromosome, position, p_value, frequency) -> str:
        fields = row(chromosome, position, p_value).split("\t")
        fields[HEADER.index("effect_allele_frequency")] = frequency
        return "\t".join(fields)

    def regions(self, summary):
        return [(r.kind, r.chromosome, r.start, r.end, r.n_variants_retained) for r in summary.regions]

    def test_common_suggestive_rows_keep_their_flanks_and_rare_ones_only_leads(self) -> None:
        rows = [
            self.at("1", 999_999, "0.5", "0.3"),       # one base outside the range
            self.at("1", 1_000_000, "0.5", "0.3"),     # its first base
            self.at("1", 2_000_000, "1e-6", "0.01"),   # common: exactly at the floor
            self.at("1", 3_000_000, "0.5", "0.001"),   # its last base, whatever its own frequency
            self.at("1", 3_000_001, "0.5", "0.3"),
            self.at("2", 5_000_000, "1e-6", "0.0099"),  # rare: a lead, no flank
            self.at("2", 5_000_500, "0.5", "0.3"),
            self.at("3", 5_000_000, "1e-6", "0.995"),  # rare by its other allele
            self.at("3", 5_000_500, "0.5", "0.3"),
            self.at("4", 5_000_000, "1e-6", "NA"),     # unknown counts as rare
            self.at("4", 5_000_500, "0.5", "0.3"),
        ]
        summary, lines = self.run_filter(rows, self.POLICY)
        self.assertEqual(self.kept(lines), [
            ("1", 1_000_000), ("1", 2_000_000), ("1", 3_000_000),
            ("2", 5_000_000), ("3", 5_000_000), ("4", 5_000_000),
        ])
        self.assertEqual(self.regions(summary), [
            ("suggestive_trans", "1", 1_000_000, 3_000_000, 3),
            ("suggestive_trans", "2", 5_000_000, 5_000_000, 1),
            ("suggestive_trans", "3", 5_000_000, 5_000_000, 1),
            ("suggestive_trans", "4", 5_000_000, 5_000_000, 1),
        ])
        self.assertEqual((summary.suggestive_leads, summary.significant_trans_regions), (3, 0))

    def test_ranges_only_add_rows_to_what_the_leads_kept(self) -> None:
        rows = [
            self.at("1", 2_000_000, "1e-6", "0.3"),    # its range ends at 3 Mb
            self.at("1", 2_970_000, "2e-6", "0.001"),  # a lead inside the range
            self.at("1", 3_010_000, "3e-6", "0.001"),  # within 100 kb of that lead
            self.at("1", 3_090_000, "4e-6", "0.001"),  # a lead outside the range
        ]
        before = self.kept(self.run_filter(rows)[1])
        summary, lines = self.run_filter(rows, self.POLICY)
        self.assertEqual(self.kept(lines), [("1", 2_000_000), ("1", 2_970_000), ("1", 3_090_000)])
        self.assertLessEqual(set(before), set(self.kept(lines)))
        self.assertEqual(summary.suggestive_leads, 1)

    def test_the_floor_is_exact_for_either_allele_and_every_missing_value_is_rare(self) -> None:
        policy = replace(self.POLICY, suggestive_min_maf=0.1)
        for frequency, common in (("0.1", True), ("0.9", True), ("0.0999", False), (".", False), ("#NA", False), ("NAN", False)):
            with self.subTest(frequency=frequency):
                summary, _ = self.run_filter([self.at("1", 5_000_000, "1e-6", frequency)], policy)
                (region,) = summary.regions
                self.assertEqual(region.end > region.start, common)

    def test_a_suggestive_row_inside_a_significant_range_opens_nothing(self) -> None:
        rows = [
            self.at("1", 2_000_000, "1e-9", "0.001"),  # significant at any frequency
            self.at("1", 2_900_000, "1e-6", "0.3"),
            self.at("1", 3_500_000, "0.5", "0.3"),
        ]
        summary, lines = self.run_filter(rows, self.POLICY)
        self.assertEqual(self.kept(lines), [("1", 2_000_000), ("1", 2_900_000)])
        self.assertEqual(self.regions(summary), [("significant_trans", "1", 1_000_000, 3_000_000, 2)])

    def test_a_row_in_overlapping_significant_and_suggestive_ranges_is_kept_once(self) -> None:
        rows = [
            self.at("1", 2_000_000, "1e-9", "0.3"),
            self.at("1", 2_500_000, "0.5", "0.3"),     # in both ranges
            self.at("1", 3_400_000, "1e-6", "0.3"),
        ]
        summary, lines = self.run_filter(rows, self.POLICY)
        self.assertEqual(len(lines), 3)
        self.assertEqual(self.regions(summary), [
            ("significant_trans", "1", 1_000_000, 3_000_000, 2),
            ("suggestive_trans", "1", 2_400_000, 4_400_000, 2),
        ])

    def test_a_file_without_frequencies_is_refused(self) -> None:
        source = self.tmp / "no-eaf.tsv"
        drop = HEADER.index("effect_allele_frequency")
        source.write_text("\n".join(
            "\t".join(f for i, f in enumerate(line) if i != drop)
            for line in (HEADER, row("1", 5, "0.5").split("\t"))
        ) + "\n")
        with self.assertRaisesRegex(RegionFilterError, "effect_allele_frequency"):
            filter_file(source, self.tmp / "out.gz", self.POLICY, NO_PANEL)


class AssociationCoverageVocabularyTest(unittest.TestCase):
    """One vocabulary for Association Coverage (#341).

    The values a release declares are `gwas`, `cis`, `cis_and_signals` and
    `signals_only`. A region policy is filtered to `cis_and_signals` or
    `signals_only` only. A frozen Acquisition Manifest records the spelling its
    run used, and it is immutable evidence, so the retired spellings are read
    through one alias rather than rewritten.
    """

    def test_the_four_values_are_the_vocabulary(self) -> None:
        self.assertEqual(ASSOCIATION_COVERAGES, ("gwas", "cis", "cis_and_signals", "signals_only"))

    def test_the_retired_spellings_read_as_their_current_ones(self) -> None:
        self.assertEqual(canonical_association_coverage("full_gwas"), "gwas")
        self.assertEqual(canonical_association_coverage("cis_plus_signals"), "cis_and_signals")

    def test_a_current_value_reads_as_itself(self) -> None:
        for value in ASSOCIATION_COVERAGES:
            with self.subTest(value=value):
                self.assertEqual(canonical_association_coverage(value), value)


if __name__ == "__main__":
    unittest.main()
