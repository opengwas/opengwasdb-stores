"""GTEx's own standard errors put into a tissue's BESD file set (manifest_generation.providers.besd.gtex_values)."""

from __future__ import annotations

import gzip
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pyarrow as pa
import pyarrow.parquet as pq
import yaml
from opengwasdb.layouts.ragged.besd_reader import BESDReader
from test_besd_provider import write as write_file_set

from manifest_generation.providers.besd.gtex_values import GtexValuesError, correct, written_scientifically

GENE, OTHER = "ENSG00000000001", "ENSG00000000002"
#: The .esi's first allele: ALT at the first two variants, REF at the third.
ESI = "1\t1:100_A_G\t0\t100\tA\tG\t0.2\n1\t1:200_A_AT\t0\t200\tA\tAT\t0.3\n1\t1:16000000_C_T\t0\t{}\tC\tT\t0.6\n"
ROWS = [
    (GENE + ".5", "chr1_100_G_A_b38", 0.2, 0.5, 0.1),
    (GENE + ".5", "chr1_200_AT_A_b38", 0.3, -0.25, 0.05),
    (OTHER + ".1", "chr1_16000000_C_T_b38", 0.4, 0.125, 0.2),
]
#: The same associations as SMR wrote them: the effect of the first allele, and other SEs.
PROBES = {GENE: [(0, 0.5, 0.2), (1, -0.25, 0.05)], OTHER: [(2, -0.125, 0.2)]}


class GtexValuesTest(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.directory = Path(held.name)

    def run_on(self, rows=ROWS, probes=PROBES, last=16000000, esi=ESI, damage=None):
        prefix = write_file_set(self.directory / "in", "1", ["a", "b", "c"], probes)
        Path(f"{prefix}.esi").write_text(esi.format(last))
        if damage:
            damage(Path(f"{prefix}.besd"))
        columns = list(zip(*rows))
        pq.write_table(pa.table({
            "gene_id": columns[0], "variant_id": columns[1], "af": pa.array(columns[2], pa.float32()),
            "slope": pa.array(columns[3], pa.float32()), "slope_se": pa.array(columns[4], pa.float32()),
        }), self.directory / "chr1.parquet")
        out = self.directory / "out"
        totals = correct(prefix, str(self.directory / "chr{}.parquet"), ["1"], out)
        reader = BESDReader(Path(f"{out}.besd"), len(probes))
        return totals, out, [
            [(int(i), round(float(b), 4), round(float(s), 4)) for i, b, s in zip(*reader.get_probe_associations(n))]
            for n in range(len(probes))
        ]

    def refuses(self, message: str, **changed) -> None:
        with self.assertRaisesRegex(GtexValuesError, message):
            self.run_on(**changed)
        self.assertEqual(list(self.directory.glob("*out*")), [])

    def test_the_published_se_replaces_the_one_smr_worked_out(self) -> None:
        totals, out, found = self.run_on()
        self.assertEqual(found, [[(0, 0.5, 0.1), (1, -0.25, 0.05)], [(2, -0.125, 0.2)]])
        self.assertEqual((totals["associations"], totals["se_changed_over_1_percent"], totals["put_back"]), (3, 1, 0))
        self.assertEqual(Path(f"{out}.esi").read_text(), ESI.format(16000000))
        self.assertEqual(yaml.safe_load(Path(f"{out}.published-values.yaml").read_text())["totals"], totals)

    def test_an_indels_reference_is_the_one_its_variant_id_names(self) -> None:
        _, out, _ = self.run_on()
        with gzip.open(f"{out}.indel-references.tsv.gz", "rt") as lines:
            self.assertEqual(lines.read(), "chromosome\tposition\tref\talt\n1\t200\tAT\tA\n")

    def test_a_round_position_is_put_right_and_its_associations_put_back(self) -> None:
        totals, out, found = self.run_on(probes={GENE: PROBES[GENE], OTHER: []}, last=1)
        self.assertEqual(found[1], [(2, -0.125, 0.2)])
        self.assertEqual(totals["put_back"], 1)
        self.assertEqual(Path(f"{out}.esi").read_text(), ESI.format(16000000))

    def test_a_position_wrong_in_another_way_is_refused(self) -> None:
        self.refuses("is named for 16000000", last=15999999)

    def test_a_position_that_is_not_written_scientifically_is_refused(self) -> None:
        self.refuses("is named for 16000001", last=1, esi=ESI.replace("16000000", "16000001"))

    def test_a_round_position_whose_name_has_other_alleles_is_refused(self) -> None:
        self.refuses("is named for 16000000", last=1, esi=ESI.replace("16000000_C_T", "16000000_C_G"))

    def test_a_variant_of_another_chromosome_is_refused(self) -> None:
        self.refuses("is not chr1_", rows=[(ROWS[0][0], "chr2_100_G_A_b38", *ROWS[0][2:]), *ROWS[1:]])

    def test_a_row_with_an_se_and_no_slope_is_refused(self) -> None:
        self.refuses("an SE and no slope", rows=[(*ROWS[0][:3], float("nan"), 0.1), *ROWS[1:]])

    def test_a_variant_with_two_frequencies_is_refused(self) -> None:
        self.refuses("more than one", rows=[*ROWS, (OTHER + ".1", "chr1_100_G_A_b38", 0.8, 0.5, float("nan"))])

    def test_a_probe_with_a_variant_twice_is_refused(self) -> None:
        self.refuses("a variant twice", probes={GENE: PROBES[GENE] + [(0, 0.5, 0.2)], OTHER: PROBES[OTHER]})

    def test_a_frequency_that_differs_by_rounding_is_one_frequency(self) -> None:
        totals, _, _ = self.run_on(rows=[*ROWS, (OTHER + ".1", "chr1_100_G_A_b38", 0.2000001, 0.5, float("nan"))])
        self.assertEqual(totals["associations"], 3)

    def test_r_writes_a_position_scientifically_only_where_that_is_shorter(self) -> None:
        found = [n for n in (10000, 100000, 120000, 1200000, 16000000, 16100000, 16000001, 123000000) if written_scientifically(n)]
        self.assertEqual(found, [100000, 16000000, 123000000])

    def test_a_snp_number_past_the_esi_is_refused(self) -> None:
        # With three SNPs, SNP 3 of the first probe would read as SNP 0 of the second.
        self.refuses("past the end", probes={GENE: [(3, 0.5, 0.2)], OTHER: PROBES[OTHER]})

    def test_a_run_that_fails_while_moving_its_files_leaves_none(self) -> None:
        moved, rename = [], Path.rename

        def second_fails(path: Path, target):
            if "out." in str(target) and str(target).endswith(".esi"):
                raise OSError("disk")
            moved.append(target)
            return rename(path, target)
        with mock.patch.object(Path, "rename", second_fails), self.assertRaises(OSError):
            self.run_on()
        self.assertTrue(moved)
        self.assertEqual(list(self.directory.glob("*out*")), [])

    def test_an_se_of_another_variant_is_refused(self) -> None:
        def damage(besd: Path) -> None:
            words = bytearray(besd.read_bytes())
            second_plane = 72 + 8 * 5 + 4 * 2
            words[second_plane:second_plane + 4] = (1).to_bytes(4, "little")
            besd.write_bytes(words)
        self.refuses("not of the same variants", damage=damage)

    def test_an_association_the_file_set_lacks_is_refused(self) -> None:
        self.refuses("its variant's position was right", probes={GENE: PROBES[GENE], OTHER: []})

    def test_an_association_gtex_did_not_publish_is_refused(self) -> None:
        self.refuses("are not in", rows=ROWS[:2] + [(OTHER + ".1", "chr1_16000000_C_T_b38", 0.4, 0.125, float("nan"))])

    def test_a_different_beta_is_refused(self) -> None:
        self.refuses("a beta on chromosome 1", rows=[(*ROWS[0][:3], 0.6, 0.1), *ROWS[1:]])

    def test_a_beta_for_the_other_allele_is_refused(self) -> None:
        self.refuses("a beta on chromosome 1", rows=[(*ROWS[0][:3], -0.5, 0.1), *ROWS[1:]])

    def test_a_different_frequency_is_refused(self) -> None:
        self.refuses("a frequency on chromosome 1", rows=[(*ROWS[0][:2], 0.8, 0.5, 0.1), *ROWS[1:]])

    def test_a_row_without_an_se_may_be_missing(self) -> None:
        totals, _, _ = self.run_on(rows=[*ROWS, (OTHER + ".1", "chr1_100_G_A_b38", 0.2, 0.5, float("nan"))])
        self.assertEqual((totals["associations"], totals["published_without_an_se"]), (3, 1))

    def test_nothing_is_overwritten(self) -> None:
        self.run_on()
        with self.assertRaisesRegex(GtexValuesError, "exists"):
            correct(self.directory / "in", str(self.directory / "chr{}.parquet"), ["1"], self.directory / "out")


if __name__ == "__main__":
    unittest.main()
