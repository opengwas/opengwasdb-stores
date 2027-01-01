"""Published betas and SEs put into a BESD file set (manifest_generation.providers.besd.published_values)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml
from opengwasdb.layouts.ragged.besd_reader import BESDReader
from test_besd_provider import write as write_file_set

from manifest_generation.providers.besd import published_values
from manifest_generation.providers.besd.published_values import PublishedValuesError

HEADER = "POS\tNEA\tEA\tBeta\tSE\tN\tENSG\tEAF\n"
PROBE, OTHER = "ENSG00000000001", "ENSG00000000002"


class FakeChain:
    """GRCh38 is GRCh37 + 900 up to 199; 200 to 299 is on the other strand; the rest is gone."""

    def __init__(self, _path: str) -> None:
        pass

    def convert_coordinate(self, chromosome: str, position: int):
        if position + 1 >= 300:
            return []
        return [(chromosome, position + 900, "+" if position + 1 < 200 else "-", 1)]


class PublishedValuesTest(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.directory = Path(held.name)
        patched = mock.patch.object(published_values, "LiftOver", FakeChain)
        patched.start()
        self.addCleanup(patched.stop)
        (self.directory / "chain").write_text("")

    @staticmethod
    def eaf(row) -> float:
        """The effect allele's frequency where the .esi gives its first allele, A, 0.2."""
        return 0.2 if (row[2] == "A") == (row[0] < 200) else 0.8

    def run_on(self, probes, rows, esi: str | None = None):
        prefix = write_file_set(self.directory / "in" / "chr1", "1", ["a", "b", "c"], probes)
        if esi is not None:
            Path(f"{prefix}.esi").write_text(esi)
        (self.directory / "chr1.tsv").write_text(HEADER + "".join("\t".join(map(str, r if len(r) == 8 else (*r, self.eaf(r)))) + "\n" for r in rows))
        out = self.directory / "out"
        with mock.patch.object(published_values, "ProcessPoolExecutor", _Here):
            totals = published_values.write(
                str(self.directory / "in" / "chr{}"), str(self.directory / "chr{}.tsv"), ["1"],
                self.directory / "chain", out,
            )
        reader = BESDReader(out / "chr1.besd", len(probes))
        return totals, out, [list(zip(*reader.get_probe_associations(i))) for i in range(len(probes))]

    def test_values_are_the_published_ones_for_the_first_allele(self) -> None:
        # The .esi's first allele is A at 1000, 1001 and 1002.
        totals, out, (first, second) = self.run_on(
            {PROBE: [(0, 0.5, 0.2), (1, -0.25, 0.1)], OTHER: [(1, 0.125, 0.3)]},
            [(100, "G", "A", 0.5, 0.15, 1183, PROBE), (101, "A", "G", 0.25, 0.1, 1183, PROBE),
             (101, "A", "G", -0.125, 0.3, 145, OTHER),
             (101, "A", "G", 0.1, 0.3, 7, ""), (101, "A", "G", 0.2, 0.3, 8, "")],
        )
        self.assertEqual([tuple(round(float(x), 4) for x in row) for row in first], [(0, 0.5, 0.15), (1, -0.25, 0.1)])
        self.assertEqual([tuple(round(float(x), 4) for x in row) for row in second], [(1, 0.125, 0.3)])
        self.assertEqual((totals["kept"], totals["left_out"], totals["se_changed_over_1_percent"]), (3, 0, 1))
        self.assertEqual((out / "sample-sizes.tsv").read_text(),
                         f"source_probe_id\tsample_size\n{PROBE}\t1183\n{OTHER}\t145\n")
        self.assertEqual(len(yaml.safe_load((out / "published-values.yaml").read_text())["chromosomes"]), 1)

    def test_an_association_this_lift_does_not_confirm_is_left_out(self) -> None:
        totals, _, (found,) = self.run_on(
            {PROBE: [(0, 0.5, 0.2), (1, 0.25, 0.1)]},
            [(100, "G", "A", 0.5, 0.2, 9, PROBE), (350, "G", "A", 0.25, 0.1, 9, PROBE)],
        )
        self.assertEqual([int(row[0]) for row in found], [0])
        self.assertEqual(totals["left_out"], 1)

    def test_a_palindrome_on_the_other_strand_takes_its_published_sign(self) -> None:
        # T>A at 200 is A>T at 1100 on the other strand: the effect allele A becomes T, the second allele.
        totals, _, (found,) = self.run_on(
            {PROBE: [(0, 0.5, 0.2)]}, [(200, "T", "A", 0.5, 0.2, 9, PROBE)],
            "".join(f"1\t{s}\t0\t{p}\tA\tT\t0.2\n" for s, p in (("a", 1100), ("b", 1101), ("c", 1102))),
        )
        self.assertEqual(round(float(found[0][1]), 4), -0.5)
        self.assertEqual(totals["signs_changed"], 1)

    def test_a_site_with_another_variants_frequency_is_refused(self) -> None:
        # The second beta matches by chance, as a small one can.
        totals, _, (found,) = self.run_on(
            {PROBE: [(0, 0.5, 0.2), (1, 0.0001, 0.1)]},
            [(100, "G", "A", 0.5, 0.2, 9, PROBE), (101, "G", "A", 0.0002, 0.1, 9, PROBE, 0.6)],
        )
        self.assertEqual([int(row[0]) for row in found], [0])
        self.assertEqual((totals["left_out"], totals["sites_with_another_variant"]), (1, 1))

    def test_different_results_and_mixed_sample_sizes_are_refused(self) -> None:
        row = (100, "G", "A", 0.5, 0.2, 9, PROBE)
        for probes, rows, message in (
            ({PROBE: [(0, 0.6, 0.2)]}, [row], "differ in size"),
            ({PROBE: [(0, 0.5, 0.2)]}, [row, (101, "G", "A", 0.5, 0.2, 8, PROBE)], "more than one N"),
            ({OTHER: [(0, 0.5, 0.2)]}, [row], "has no ENSG00000000002"),
            ({PROBE: [(0, 0.5, 0.2)]}, [row, row], "a variant twice"),
        ):
            with self.subTest(message), self.assertRaisesRegex(PublishedValuesError, message):
                try:
                    self.run_on(probes, rows)
                finally:
                    for path in (self.directory / "out").glob("*"):
                        path.unlink()
                    (self.directory / "out").rmdir()


class _Here:
    """A pool that runs in this process, so the chain can be stood in for."""

    def __init__(self, _workers: int) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    map = staticmethod(map)


if __name__ == "__main__":
    unittest.main()
