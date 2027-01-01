#!/usr/bin/env python3
"""OGS-00009's Increment from its reviewed table: what a row must show before it is written (#647).

A stand-in resolver answers for each study, so the tests read no reference; the files, their
records and their checksums are real.
"""

from __future__ import annotations

import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from manifest_generation import REPO_ROOT
from manifest_generation.p_value_tests import DIRECTION_CHECK_COLUMNS, read_direction_checks
from manifest_generation.providers.ukb_b import increment as splice
from ogstores import increment as registry_increment

SPLICE = REPO_ROOT / "resources" / "generators" / "ukb-b" / "splice-0001"
SHA = {name: hashlib.sha256(name.encode()).hexdigest() for name in ("chain", "37", "38")}
RESOLVER = """#!/usr/bin/env python3
import csv, json, pathlib, sys
rows = list(csv.DictReader(open(sys.argv[2]), delimiter="\\t")); out = pathlib.Path(sys.argv[3]); out.mkdir(exist_ok=True)
answers = json.loads((pathlib.Path(__file__).parent / "answers.json").read_text())
for row in rows:
    record = {"error": None, "ancestry": {"assigned_ancestry": "EUR", "dominant_superpop": "EUR",
              "eaf_orientation": "passed", "eaf_orientation_r": 0.98}, "diagnostics": {"effect_consistency": {"refused": False}}}
    record["ancestry"].update(answers.get(row["analysis_id"], {}))
    (out / f"{row['analysis_id']}.json").write_text(json.dumps(record))
(out / "index.json").write_text(json.dumps({"opengwasdb_version": "0", "opengwasdb_git_hash": "0" * 40}))
"""


def _read(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(text.splitlines(), delimiter="\t"))


class Render(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="ukb-b-increment-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.resolver = self.root / "resolver"
        self.resolver.write_text(RESOLVER)
        self.resolver.chmod(0o755)
        self.answers: dict[str, dict] = {}
        for name in ("ref_freqs.hg38.tsv.gz", "ancestry_groups.tsv"):
            (self.root / name).write_text(name)
        settings = tuple(str(self.root / Path(s).name) if s.startswith("/") else s for s in splice.SETTINGS)
        patch = mock.patch.object(splice, "SETTINGS", settings)
        patch.start()
        self.addCleanup(patch.stop)
        granted = mock.patch.object(splice.licences, "licence_for",
                                    side_effect=lambda _table, study: mock.Mock(licence="CC0-1.0"))
        granted.start()
        self.addCleanup(granted.stop)
        (self.root / "stores" / "OGS-00009").mkdir(parents=True)
        # The Store's table as it stood before this Increment was published into it.
        with (REPO_ROOT / "stores/OGS-00009/analyses.tsv").open() as handle:
            held = handle.readline().rstrip("\n").split("\t")
        self.header = "\t".join(c for c in held if c not in splice.ADDED_COLUMNS) + "\n"
        (self.root / "stores/OGS-00009/analyses.tsv").write_text(self.header)
        self.rows = [self.study("ukb-d-1", cases=20, controls=80), self.study("ukb-a-2"), self.study("GCST1")]

    def file(self, name: str, text: str) -> tuple[Path, str]:
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        return path, hashlib.sha256(text.encode()).hexdigest()

    def study(self, name: str, cases: int = 0, controls: int = 0) -> dict[str, str]:
        """A study lifted from GRCh37, then rescaled where it has cases; the last record names its file."""
        source, source_sha = self.file(f"source/{name}.vcf.gz", f"{name} as published")
        lifted, lifted_sha = self.file(f"lifted/{name}.h.tsv.gz", f"{name} on GRCh38")
        self.file(f"lifted/{name}.conversion.json", json.dumps({
            "source_file": str(source), "source_sha256": source_sha, "output_file": str(lifted),
            "output_sha256": lifted_sha, "chain_sha256": SHA["chain"], "grch37_sha256": SHA["37"],
            "grch38_sha256": SHA["38"], "tools": "bcftools", "converter_version": 1, "rows_read": 10,
            "rows_written": 9, "rows_lost": 1, "lost_by_reason": {"UnmappedAnchors": 1}}))
        prepared = lifted
        if cases:
            prepared, prepared_sha = self.file(f"rescaled/{name}.h.tsv.gz", f"{name} as log odds")
            self.file(f"rescaled/{name}.repair.json", json.dumps({
                "source_file": str(lifted), "source_sha256": lifted_sha, "output_file": str(prepared),
                "output_sha256": prepared_sha, "repair": "linear_0_1", "fault": "linear_0_1", "repair_tool": "t",
                "repair_tool_version": "7", "case_fraction": cases / (cases + controls)}))
        catalog = name.startswith("GCST")
        row = dict.fromkeys(_read((SPLICE / "analyses.tsv").read_text())[0], "")
        return row | {
            "analysis_id": name, "source_collection_id": "gwas-catalog-ssf" if catalog else "opengwas-gwas-vcf",
            "analysis_label": f"Trait of {name}", "source_file": str(source), "source_sha256": source_sha,
            "prepared_file": str(prepared), "stored_effect_scale": "log_or" if cases else "sd",
            "sample_size": str(cases + controls or 100), "n_cases": str(cases or ""), "n_controls": str(controls or ""),
            "maf_threshold": "0.125" if cases else "", "eaf_source": "study",
            "license": "CC0-1.0" if catalog else "UK Biobank terms of access",
        }

    def render(self, **options):
        table = self.root / "table.tsv"
        table.write_text(splice._tsv(list(self.rows[0]), self.rows))
        (self.root / "answers.json").write_text(json.dumps(self.answers))
        return splice.render(
            table, out=self.root / "rendered", work_dir=self.root / "work", resolver=self.resolver, reason="Test",
            commands=("test",), workers=2, registry_root=self.root / "stores", area_root=self.root / "area", **options)

    def refused(self, message: str) -> None:
        with self.assertRaisesRegex(splice.SpliceError, message):
            self.render()
        self.assertFalse((self.root / "rendered").exists())

    def test_each_row_reads_its_prepared_file_on_grch38_with_its_own_floor(self) -> None:
        candidate = self.render()
        rows = {row["analysis_id"]: row for row in _read(candidate.analyses_tsv)}
        columns = candidate.analyses_tsv.splitlines()[0].split("\t")
        self.assertEqual(columns, [*self.header.rstrip("\n").split("\t"), *splice.ADDED_COLUMNS])
        case, linear = rows["ukb-d-1"], rows["ukb-a-2"]
        self.assertEqual(case["checksum"], hashlib.sha256(Path(case["source_file"]).read_bytes()).hexdigest())
        self.assertEqual((case["sample_size_kind"], case["maf_threshold"], case["source_assembly"]),
                         ("case_control", "0.125", "hg38"))
        self.assertEqual((linear["sample_size_kind"], linear["maf_threshold"]), ("total", "NaN"))
        self.assertEqual({row["ancestry_assignment_method"] for row in rows.values()}, {"af_assigned"})
        self.assertEqual([row["analysis_index"] for row in rows.values()], ["0", "1", "2"])

    def test_the_sidecars_name_what_was_done_to_each_file_from_its_original(self) -> None:
        sidecars = self.render().sidecars
        repair, = _read(sidecars["source_repairs.tsv"])
        self.assertEqual((repair["analysis_id"], repair["original_sha256"], json.loads(repair["parameters"])),
                         ("ukb-d-1", self.rows[0]["source_sha256"], {"case_fraction": 0.2}))
        lifts = {row["analysis_id"]: row for row in _read(sidecars["source_lifts.tsv"])}
        self.assertEqual(set(lifts), {"ukb-d-1", "ukb-a-2", "GCST1"})
        # Lifted then rescaled: both lines name the original and the file the row reads.
        self.assertEqual((lifts["ukb-d-1"]["original_sha256"], lifts["ukb-d-1"]["sha256"]),
                         (repair["original_sha256"], repair["sha256"]))

    def test_each_source_collection_is_declared_with_its_rows_and_terms(self) -> None:
        sources = self.render().source_snapshot["sources"]
        self.assertEqual({s["source_collection_id"]: s["rows"] for s in sources},
                         {"opengwas-gwas-vcf": 2, "gwas-catalog-ssf": 1})
        for source in sources:
            self.assertEqual(registry_increment._source_entry_errors("source", source, True, "2026-12-30"), [])
            self.assertTrue(Path(source["resolver_receipt"]).is_file())

    def test_a_file_made_from_another_source_is_refused(self) -> None:
        self.rows[1]["source_sha256"] = "0" * 64
        self.refused("ukb-a-2: .* not the reviewed")

    def test_a_file_changed_since_its_record_is_refused(self) -> None:
        Path(self.rows[2]["prepared_file"]).write_text("other bytes")
        self.refused("GCST1: ")

    def test_a_file_rescaled_with_other_counts_is_refused(self) -> None:
        self.rows[0]["n_cases"] = "21"
        self.refused("case fraction 0.2, not its own 21 cases")

    def test_a_scale_its_file_does_not_have_is_refused(self) -> None:
        self.rows[1].update(stored_effect_scale="log_or", n_cases="5", n_controls="5")
        self.refused("ukb-a-2 stores log_or and its file was not rescaled")

    def test_a_study_the_resolver_does_not_admit_stops_the_render(self) -> None:
        for answer, message in (({"eaf_orientation": "failed"}, "not those of its effect alleles"),
                                ({"assigned_ancestry": None, "dominant_superpop": "EAS"}, "EAS, not EUR")):
            with self.subTest(message):
                self.answers = {"GCST1": answer}
                self.refused(message)

    def borrow(self, outcome: str = "passed", sha256: str = "") -> None:
        """GCST1's frequencies are another study's, as the engine then answers, with one direction check."""
        self.rows[2]["eaf_source"] = "reference_panel"
        self.answers = {"GCST1": {"assigned_ancestry": "EUR", "dominant_superpop": None, "eaf_orientation": "unverified"}}
        read = hashlib.sha256(Path(self.rows[2]["prepared_file"]).read_bytes()).hexdigest()
        (self.root / "direction-checks.tsv").write_text("\t".join(DIRECTION_CHECK_COLUMNS) + "\n" + "\t".join(
            ("GCST1", sha256 or read, "ukb-b-1", "900", "0.9" if outcome == "passed" else "-0.9", outcome, "", "test", "same trait")) + "\n")

    def test_borrowed_frequencies_are_admitted_on_a_direction_check_of_the_file_read(self) -> None:
        self.borrow()
        rows = {row["analysis_id"]: row for row in _read(self.render().analyses_tsv)}
        self.assertEqual(rows["GCST1"]["ancestry_assignment_method"], "source_trusted_no_af")

    def test_borrowed_frequencies_with_no_such_check_or_a_failed_one_are_refused(self) -> None:
        for options, message in (({"sha256": "0" * 64}, "no direction check names the file"),
                                 ({"outcome": "failed"}, "run against ukb-b-1")):
            with self.subTest(message):
                self.borrow(**options)
                self.refused(message)

    def test_a_study_declared_per_sd_needs_a_scale_check_of_the_file_read(self) -> None:
        self.rows[1]["original_sd_method"] = "declared_standardised"
        self.refused("no scale check names the file")
        sha = hashlib.sha256(Path(self.rows[1]["prepared_file"]).read_bytes()).hexdigest()
        header = "analysis_id\tsource_sha256\timplied_sd\toutcome\treason\n"
        self.file("scale-checks.tsv", f"{header}ukb-a-2\t{sha}\t0.6\tfits\t\n")
        self.refused("implies an SD of 0.6")
        self.file("scale-checks.tsv", f"{header}ukb-a-2\t{sha}\t0.6\taccepted\tcovariates\n")
        self.render()

    def test_a_licence_its_collections_table_does_not_give_is_refused(self) -> None:
        self.rows[2]["license"] = "EBI GWAS Catalog terms of use"
        self.refused("GCST1: its licence is")

    def test_a_mostly_european_study_keeps_its_sources_label(self) -> None:
        self.answers = {"GCST1": {"assigned_ancestry": None}}
        rows = {row["analysis_id"]: row for row in _read(self.render().analyses_tsv)}
        self.assertEqual(rows["GCST1"]["ancestry_assignment_method"], "source_fallback")

    def test_a_trial_takes_only_the_studies_it_names(self) -> None:
        self.assertEqual(len(_read(self.render(only=["GCST1"]).analyses_tsv)), 1)
        with self.assertRaisesRegex(splice.SpliceError, "has no nobody"):
            self.render(only=["nobody"])


class ReviewedTable(unittest.TestCase):
    """The committed table agrees with itself and with what the owner admitted."""

    def setUp(self) -> None:
        self.rows = splice.read_table(SPLICE / "analyses.tsv")

    def test_every_row_is_in_a_data_set_the_owner_admitted(self) -> None:
        admitted = registry_increment.SEVERAL_SOURCE_STORES[splice.STORE_ID]
        self.assertEqual([r["analysis_id"] for r in self.rows if not any(d.holds(r) for d in admitted)], [])

    def test_the_store_holds_each_row_as_its_published_increment_gave_it(self) -> None:
        bundle = REPO_ROOT / "stores/OGS-00009"
        held = {r["analysis_id"]: r for r in _read((bundle / "analyses.tsv").read_text())}
        given = {r["analysis_id"]: r for r in _read((bundle / "increments/0001/analyses.tsv").read_text())}
        self.assertEqual(set(given), {r["analysis_id"] for r in self.rows})
        self.assertEqual([name for name, row in given.items()
                          if {**row, "analysis_index": ""} != {**held.get(name, {}), "analysis_index": ""}], [])

    def test_each_row_has_the_licence_its_collections_table_gives_it(self) -> None:
        self.assertEqual([why for row in self.rows if (why := splice.licence_problem(row))], [])

    def test_each_study_with_borrowed_frequencies_has_a_direction_check_that_agrees(self) -> None:
        checks = read_direction_checks(SPLICE / "direction-checks.tsv")
        self.assertEqual(set(checks), {r["analysis_id"] for r in self.rows if r["eaf_source"] == "reference_panel"})
        self.assertNotIn("failed", {check.outcome for check in checks.values()})

    def test_each_study_declared_per_sd_has_a_scale_check_that_accepts_its_file(self) -> None:
        checks = {r["analysis_id"]: r for r in _read((SPLICE / "scale-checks.tsv").read_text())}
        declared = {r["analysis_id"] for r in self.rows
                    if r["stored_effect_scale"] == "sd" and r["original_sd_method"] == "declared_standardised"}
        self.assertEqual(set(checks), declared)
        for check in checks.values():
            fits = 0.9 < float(check["implied_sd"]) < 1.1
            self.assertEqual((check["outcome"], bool(check["reason"])), ("fits", False) if fits else ("accepted", True))

    def test_a_study_with_borrowed_frequencies_and_no_floor_reads_the_copy_without_gaps(self) -> None:
        for r in self.rows:
            if r["eaf_source"] == "reference_panel" and not r["maf_threshold"]:
                self.assertIn("/ukb-b-d-frequency-only/", r["prepared_file"])

    def test_the_repairs_are_the_rescaled_rows_with_the_same_counts(self) -> None:
        repairs = {r["analysis_id"]: (r["n_cases"], r["n_controls"]) for r in _read((SPLICE / "repairs.tsv").read_text())}
        self.assertEqual(repairs, {r["analysis_id"]: (r["n_cases"], r["n_controls"]) for r in self.rows
                                   if r["source_collection_id"] == "opengwas-gwas-vcf" and r["n_cases"]})

    def test_a_repeat_is_left_out_and_the_study_it_repeats_is_in(self) -> None:
        ids, repeats = {r["analysis_id"] for r in self.rows}, _read((SPLICE / "repeats.tsv").read_text())
        self.assertEqual(ids & {r["analysis_id"] for r in repeats}, set())
        self.assertEqual({r["same_as"] for r in repeats} - ids, set())

    def test_a_study_with_cases_has_a_floor_of_25_expected_minor_alleles_in_its_smaller_group(self) -> None:
        for row in self.rows:
            if row["n_cases"]:
                floor = 25 / (2 * min(int(row["n_cases"]), int(row["n_controls"])))
                with self.subTest(row["analysis_id"]):
                    self.assertAlmostEqual(float(row["maf_threshold"]) / floor, 1, places=4)


if __name__ == "__main__":
    unittest.main()
