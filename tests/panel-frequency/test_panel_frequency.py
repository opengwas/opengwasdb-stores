#!/usr/bin/env python3
"""Filling missing frequencies from a panel of a few variants (#640).

The tests need gawk and bgzip, which the `gwas-vcf` pixi environment has:
`pixi run -e gwas-vcf test-panel-frequency`. They skip without them.
"""

from __future__ import annotations

import gzip
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from manifest_generation import panel_frequency as filler

GAWK, BGZIP = shutil.which("gawk"), shutil.which("bgzip")
HEADER = "chromosome base_pair_location effect_allele other_allele beta standard_error effect_allele_frequency p_value"
#: Twenty A>G SNPs at 1:1001..1020, frequencies 0.04 to 0.80, that make a file
#: mostly on the panel and give a correlation something to work with.
COMMON = {1001 + i: round(0.04 * (i + 1), 2) for i in range(20)}


def _panel(root: Path) -> filler.Panel:
    blocks = {
        "1/0-5000": [*(f"1:{pos}:A:G\t{pos}\t{f}" for pos, f in COMMON.items()), "1:2000:C:T\t2000\t0.033500999212265015",
                     "1:3000:A:AT\t3000\t0.2", "1:4000:A:T\t4000\t0.3", "1:5000:G:A\t5000\t0.004"],
        # The block after repeats the boundary variant.
        "1/5000-9000": ["1:5000:G:A\t5000\t0.004", "1:6000:CA:GT\t6000\t0.1"],
        "X/0-9000": ["X:100:C:A\t100\t0.25"],
    }
    for block, rows in blocks.items():
        path = root / f"{block}.tsv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("cpra\tposition\talt_frequency\n" + "\n".join(rows) + "\n")
    (root / "cpra_panel.json").write_text(json.dumps({"cpra_panel": {"blocks": {block: {} for block in blocks}}}))
    return filler.Panel.load(root, "OGL-TEST")


def _write(path: Path, rows: list[str], header: str = HEADER, end: str = "\n") -> Path:
    lines = ["\t".join(line.split(" ")) for line in [header, *rows]]
    path.write_bytes(gzip.compress((end.join(lines) + end).encode()))
    return path


def _common(frequency: str = "NA", extra: str = "") -> list[str]:
    return [f"1 {pos} G A 0.1 0.01 {frequency} 0.5{extra}" for pos in COMMON]


def _read(path: Path) -> list[dict[str, str]]:
    with gzip.open(path, "rt", newline="") as handle:
        names = handle.readline().rstrip("\n").split("\t")
        return [dict(zip(names, line.rstrip("\n").split("\t"))) for line in handle]


@unittest.skipUnless(GAWK and BGZIP, "no gawk or bgzip")
class PanelFrequency(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.out = self.root / "out"
        self.out.mkdir()
        self.panel = _panel(self.root / "panel" / "EUR")

    def fill(self, *sources: Path, jobs: int = 1, gaps: bool = False, **columns: filler.OwnColumn) -> dict[str, object]:
        outcomes: dict[str, object] = {}
        inputs = [(filler.analysis_id(path), path) for path in sources]
        failed = filler.fill_all(
            inputs, self.out, self.panel, columns, jobs=jobs, gawk=str(GAWK), bgzip=str(BGZIP),
            gaps=gaps, report=outcomes.__setitem__)
        self.assertEqual(failed, sum(isinstance(value, Exception) for value in outcomes.values()))
        self.assertEqual([path.name for path in self.out.iterdir() if path.name.startswith(".")], [])
        return outcomes

    def rows(self, name: str) -> dict[tuple[str, str, str], dict[str, str]]:
        return {(row["base_pair_location"], row["effect_allele"], row["other_allele"]): row
                for row in _read(self.out / f"{name}.h.tsv.gz")}

    def test_a_snp_takes_the_frequency_of_its_effect_allele(self) -> None:
        source = _write(self.root / "a.h.tsv.gz", [
            *_common(), "1 2000 T C 0.1 0.01 NA 0.5", "1 2000 c t 0.1 0.01 NA 0.5",
            "1 4000 T A 0.1 0.01 NA 0.5", "1 4000 A T 0.1 0.01 NA 0.5", "chr23 100 A C 0.1 0.01 NA 0.5",
            "1 6000 CA GT 0.1 0.01 NA 0.5"])
        record = self.fill(source)["a"]
        rows = self.rows("a")
        self.assertEqual(rows["2000", "T", "C"]["effect_allele_frequency"], "0.0335009992")
        self.assertAlmostEqual(float(rows["2000", "c", "t"]["effect_allele_frequency"]), 1 - 0.033500999212265015, 9)
        self.assertEqual(rows["4000", "T", "A"]["effect_allele_frequency"], "0.3")
        self.assertEqual(rows["4000", "A", "T"]["effect_allele_frequency"], "0.7")
        self.assertEqual(rows["100", "A", "C"]["effect_allele_frequency"], "0.25")
        self.assertEqual(rows["6000", "CA", "GT"]["effect_allele_frequency"], "0.9")
        self.assertEqual({row["frequency_source"] for row in rows.values()}, {"OGL-TEST"})
        self.assertEqual((record["rows"], record["rows_with_frequency"]), (26, 26))
        self.assertEqual(json.loads((self.out / "a.frequency.json").read_text()), record)

    def test_a_filled_file_says_its_frequencies_are_the_panels_only_for_the_bytes_its_record_names(self) -> None:
        """What a renderer writes as `eaf_source` (opengwasdb ADR 0123): blank, the study's own, unless the panel's."""
        source = _write(self.root / "a.h.tsv.gz", [*_common(), "1 2000 T C 0.1 0.01 NA 0.5"])
        record = self.fill(source)["a"]
        filled = self.out / "a.h.tsv.gz"
        self.assertEqual(filler.eaf_source(filled, str(record["output_sha256"])), "reference_panel")
        with self.assertRaisesRegex(filler.FrequencyError, "a.frequency.json names other bytes than"):
            filler.eaf_source(filled, "0" * 64)
        self.assertEqual(filler.eaf_source(source, str(record["source_sha256"])), "")

    def test_an_indel_matches_only_with_the_reference_as_its_other_allele(self) -> None:
        self.fill(_write(self.root / "a.h.tsv.gz", [
            *_common(), "1 3000 AT A 0.1 0.01 NA 0.5", "1 3000 A AT 0.1 0.01 NA 0.5"]))
        rows = self.rows("a")
        self.assertEqual(rows["3000", "AT", "A"]["effect_allele_frequency"], "0.2")
        self.assertEqual((rows["3000", "A", "AT"]["effect_allele_frequency"],
                          rows["3000", "A", "AT"]["frequency_source"]), ("NA", "NA"))

    def test_the_older_layouts_reverse_strand_snps_are_put_on_the_forward_strand(self) -> None:
        header = f"{HEADER} hm_effect_allele hm_other_allele hm_code"
        rows = [*_common(extra=" G A 10"), "1 2000 A G 0.1 0.01 NA 0.5 T C 12", "1 5000 T C -0.1 0.01 NA 0.5 G A 13",
                "1 4000 T A 0.1 0.01 NA 0.5 NA NA 9"]
        record = self.fill(_write(self.root / "a.h.tsv.gz", rows, header))["a"]
        out = self.rows("a")
        self.assertEqual((out["2000", "T", "C"]["effect_allele_frequency"], out["2000", "T", "C"]["beta"]),
                         ("0.0335009992", "0.1"))
        self.assertEqual((out["5000", "A", "G"]["effect_allele_frequency"], out["5000", "A", "G"]["beta"]),
                         ("0.004", "-0.1"))
        self.assertEqual(out["4000", "T", "A"]["effect_allele_frequency"], "NA")
        self.assertEqual((record["alleles_complemented"], record["strand_unknown"]), (2, 1))

    def test_the_newer_layouts_alleles_are_already_harmonised(self) -> None:
        rows = [*_common(extra=" 10"), "1 2000 T C 0.1 0.01 NA 0.5 12"]
        record = self.fill(_write(self.root / "a.h.tsv.gz", rows, f"{HEADER} hm_code"))["a"]
        self.assertEqual(self.rows("a")["2000", "T", "C"]["effect_allele_frequency"], "0.0335009992")
        self.assertEqual(record["alleles_complemented"], 0)

    def test_a_row_off_the_panel_is_kept_without_a_frequency(self) -> None:
        # Another position, a third allele, and the other strand's spelling.
        record = self.fill(_write(self.root / "a.h.tsv.gz", [
            *_common(), "1 1500 G A 0.1 0.01 NA 0.5", "1 2000 G C 0.1 0.01 NA 0.5", "1 2000 A G 0.1 0.01 NA 0.5"]))["a"]
        rows = self.rows("a")
        for key in (("1500", "G", "A"), ("2000", "G", "C"), ("2000", "A", "G")):
            self.assertEqual(rows[key]["effect_allele_frequency"], "NA")
        self.assertEqual((record["rows"], record["rows_on_panel"]), (23, 20))

    def test_other_cells_are_untouched_and_line_endings_are_normalised(self) -> None:
        header = "p_value effect_allele other_allele beta note hm_effect_allele_frequency base_pair_location chromosome"
        rows = [f"1.50E-08 g a -0.1000 x|{pos} NA {pos} 1" for pos in COMMON]
        self.fill(_write(self.root / "a.h.tsv.gz", rows, header, "\r\n"))
        with gzip.open(self.out / "a.h.tsv.gz", "rt", newline="") as handle:
            lines = handle.read().split("\n")
        self.assertEqual(lines[0].split("\t"), [*header.split(), "effect_allele_frequency", "frequency_source"])
        self.assertEqual(["\t".join(line.split("\t")[:8]) for line in lines[1:-1]], ["\t".join(r.split(" ")) for r in rows])
        self.assertEqual(lines[1].split("\t")[8:], ["0.04", "OGL-TEST"])

    def test_a_study_with_its_own_frequencies_is_refused(self) -> None:
        rows = [*_common(), "1 2000 T C 0.1 0.01 0.03 0.5"]
        outcome = self.fill(_write(self.root / "a.h.tsv.gz", rows))["a"]
        self.assertIn("usable frequencies of its own", str(outcome))
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_placeholder_frequency_is_replaced(self) -> None:
        self.fill(_write(self.root / "a.h.tsv.gz", _common("0.0")))
        self.assertEqual(self.rows("a")["1001", "G", "A"]["effect_allele_frequency"], "0.04")

    def test_a_file_mostly_off_the_panel_is_refused(self) -> None:
        rows = [f"1 {pos + 5000} G A 0.1 0.01 NA 0.5" for pos in COMMON]
        self.assertIn("GRCh38", str(self.fill(_write(self.root / "a.h.tsv.gz", rows))["a"]))

    def own(self, value) -> Path:
        rows = [f"1 {pos} G A 0.1 0.01 NA 0.5 {value(f)}" for pos, f in COMMON.items()]
        return _write(self.root / "a.h.tsv.gz", [*rows, "1 1500 G A 0.1 0.01 NA 0.5 0.11", "1 2000 T C 0.1 0.01 NA 0.5 NA"],
                      f"{HEADER} af")

    def test_a_reviewed_column_is_taken_instead_of_the_panel(self) -> None:
        source = self.own(lambda f: round(f + 0.01, 3))
        record = self.fill(source, a=filler.OwnColumn("af", False))["a"]
        rows = self.rows("a")
        self.assertEqual(rows["1001", "G", "A"]["effect_allele_frequency"], "0.05")
        # Its own where the panel has none, and none where it gives none itself.
        self.assertEqual(rows["1500", "G", "A"]["effect_allele_frequency"], "0.11")
        self.assertEqual(rows["2000", "T", "C"]["effect_allele_frequency"], "NA")
        self.assertEqual(rows["1500", "G", "A"]["frequency_source"], "source:af")
        self.assertGreater(record["panel_correlation"], 0.99)

    def test_a_reviewed_column_on_the_wrong_allele_is_refused(self) -> None:
        source = self.own(lambda f: round(1 - f, 3))
        self.assertIn("r = -1", str(self.fill(source, a=filler.OwnColumn("af", False))["a"]))
        self.fill(source, a=filler.OwnColumn("af", True))
        self.assertEqual(self.rows("a")["1001", "G", "A"]["effect_allele_frequency"], "0.04")

    def partial(self, own: object, *extra: str) -> Path:
        """Fifteen of the common SNPs with a frequency of the file's own, five without."""
        rows = [f"1 {pos} G A 0.1 0.01 {'NA' if i % 4 == 0 else own(f)} 0.5" for i, (pos, f) in enumerate(COMMON.items())]
        return _write(self.root / "a.h.tsv.gz", [*rows, *extra])

    def test_filling_gaps_keeps_every_frequency_the_file_reports(self) -> None:
        source = self.partial(
            lambda f: f"{f + 0.01:.4f}", "1 2000 T C -0.2 0.03 NA 1e-9", "1 5000 A G 0.1 0.01 0 0.5",
            "1 1500 G A 0.1 0.01 0.1100 0.5", "1 1501 G A 0.1 0.01 NA 0.5")
        self.assertIn("usable frequencies of its own", str(self.fill(source)["a"]))
        record = self.fill(source, gaps=True)["a"]
        before, after = _read(source), _read(self.out / "a.h.tsv.gz")
        for old, new in zip(before, after, strict=True):
            self.assertEqual({k: v for k, v in old.items() if k != "effect_allele_frequency"},
                             {k: v for k, v in new.items() if k not in ("effect_allele_frequency", "frequency_source")})
            if old["effect_allele_frequency"] != "NA":
                self.assertEqual((new["effect_allele_frequency"], new["frequency_source"]),
                                 (old["effect_allele_frequency"], "reported"))
        rows = self.rows("a")
        self.assertEqual(rows["1001", "G", "A"]["effect_allele_frequency"], "0.04")
        self.assertEqual(rows["1001", "G", "A"]["frequency_source"], "OGL-TEST")
        self.assertEqual(rows["2000", "T", "C"]["effect_allele_frequency"], "0.0335009992")
        self.assertEqual(rows["1501", "G", "A"]["frequency_source"], "NA")
        self.assertEqual((record["rows"], record["rows_with_reported_frequency"], record["rows_with_frequency"]), (24, 17, 22))

    def test_gaps_are_not_filled_beside_frequencies_of_the_other_allele_or_none(self) -> None:
        self.assertIn("r = -1", str(self.fill(self.partial(lambda f: round(1 - f, 3)), gaps=True)["a"]))
        self.assertIn("r = None", str(self.fill(_write(self.root / "b.h.tsv.gz", _common()), gaps=True)["b"]))

    def test_a_record_from_before_the_option_is_still_up_to_date(self) -> None:
        source = _write(self.root / "a.h.tsv.gz", _common())
        self.fill(source)
        path = self.out / "a.frequency.json"
        record = json.loads(path.read_text())
        del record["fill_gaps"]
        path.write_text(json.dumps(record))
        self.assertTrue(self.fill(source)["a"]["skipped"])

    def test_a_truncated_file_fails_alone(self) -> None:
        good = _write(self.root / "good.h.tsv.gz", _common())
        bad = self.root / "bad.h.tsv.gz"
        bad.write_bytes(good.read_bytes()[:-20])
        outcomes = self.fill(bad, good, self.root / "gone.h.tsv.gz")
        self.assertIsInstance(outcomes["bad"], filler.FrequencyError)
        self.assertIsInstance(outcomes["gone"], OSError)
        self.assertEqual(outcomes["good"]["rows"], 20)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["good.frequency.json", "good.h.tsv.gz"])

    def test_a_batch_resumes_and_a_changed_choice_is_redone(self) -> None:
        source = self.own(lambda f: f)
        self.assertNotIn("skipped", self.fill(source)["a"])
        self.assertTrue(self.fill(source)["a"]["skipped"])
        self.assertNotIn("skipped", self.fill(source, a=filler.OwnColumn("af", False))["a"])

    def test_several_workers_fill_every_file(self) -> None:
        sources = [_write(self.root / f"s{i}.h.tsv.gz", _common()) for i in range(7)]
        self.assertEqual(len(self.fill(*sources, jobs=3)), 7)
        self.assertEqual(len(list(self.out.glob("*.frequency.json"))), 7)


class FrequencyColumns(unittest.TestCase):
    def read(self, *rows: str) -> dict[str, filler.OwnColumn]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "columns.tsv"
            path.write_text("\n".join(["analysis_id\tcolumn\tallele\treason", *rows]) + "\n")
            return filler.read_frequency_columns(path)

    def test_each_row_names_a_column_an_allele_and_a_reason(self) -> None:
        self.assertEqual(self.read("A\taf\teffect\tseen", "B\tfreq\tother\tseen"),
                         {"A": filler.OwnColumn("af", False), "B": filler.OwnColumn("freq", True)})
        for row in ("A\taf\tminor\tseen", "A\taf\teffect\t", "A\t\teffect\tseen"):
            with self.assertRaises(filler.FrequencyError):
                self.read(row)
        with self.assertRaises(filler.FrequencyError):
            self.read("A\taf\teffect\tseen", "A\tfreq\teffect\tseen")


if __name__ == "__main__":
    unittest.main()
