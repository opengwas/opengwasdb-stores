#!/usr/bin/env python3
"""The GWAS Catalog Acquisition Manifest writer: download passes -> one manifest (#283).

The EBI downloader writes one status manifest per acquisition pass. The writer
overlays them, earliest first -- a later pass wins for every Analysis it
covers, and may not turn a ready Analysis into a non-ready one -- into one
canonical Acquisition Manifest, and records the passes it read beside it.

Run from the repository root:
    python3 tests/freeze/test_gwas_catalog_acquisition_manifest.py
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

import yaml

from manifest_generation import panel_frequency
from manifest_generation.acquisition_manifest import load_acquisition_manifest
from manifest_generation.providers.gwas_catalog.write_acquisition_manifest import (
    AcquisitionPass,
    main,
    parse_freeze_inputs,
    parse_pass_arguments,
    read_acquisition_pass,
    write_from_passes,
)
from manifest_generation.source_inventory import InventoryError, PreflightConfigError, sha256_file

PASS_HEADER = (
    "analysis_id", "publication_pmid", "trait", "study_design", "sample_size", "status",
    "data_url", "yaml_url", "data_file", "yaml_file", "data_bytes", "yaml_bytes",
    "sha256", "seconds", "error",
)


def ready(analysis_id: str, sha: str) -> dict[str, str]:
    return {
        "analysis_id": analysis_id, "publication_pmid": "1", "trait": "Height",
        "study_design": "quantitative", "sample_size": "100", "status": "ok",
        "data_url": f"https://ftp/{analysis_id}.h.tsv.gz", "yaml_url": f"https://ftp/{analysis_id}.h.tsv.gz-meta.yaml",
        "data_file": f"/mirror/{analysis_id}.h.tsv.gz", "yaml_file": f"/mirror/{analysis_id}.h.tsv.gz-meta.yaml",
        "data_bytes": "1000", "yaml_bytes": "800", "sha256": sha * 64, "seconds": "3.1",
    }


def failed(analysis_id: str) -> dict[str, str]:
    return {
        "analysis_id": analysis_id, "publication_pmid": "1", "trait": "Height",
        "study_design": "quantitative", "sample_size": "100", "status": "data_failed",
        "data_url": f"https://ftp/{analysis_id}.h.tsv.gz", "seconds": "0.4",
        "error": "curl: (28) timed out",
    }


class AcquisitionManifestWriterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.out = self.tmp / "acquisition-manifest.tsv"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_pass(self, name: str, rows) -> Path:
        path = self.tmp / f"{name}.tsv"
        lines = ["\t".join(PASS_HEADER)] + ["\t".join(row.get(c, "") for c in PASS_HEADER) for row in rows]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_a_later_pass_wins_for_the_analyses_it_covers(self) -> None:
        base = self.write_pass("base", [failed("GCST1"), ready("GCST2", "b")])
        retry = self.write_pass("retry", [ready("GCST1", "a")])
        lineage = write_from_passes(
            (AcquisitionPass("base", base), AcquisitionPass("retry_transient", retry)), self.out
        )
        manifest = load_acquisition_manifest(self.out)
        self.assertEqual(
            [(entry.source_analysis_id, entry.status) for entry in manifest.entries],
            [("GCST1", "ok"), ("GCST2", "ok")],
        )
        entry = manifest.entry("GCST1")
        self.assertEqual(
            (entry.location, entry.bytes, entry.sha256, entry.source_url, entry.sidecar_location, entry.sidecar_bytes),
            ("/mirror/GCST1.h.tsv.gz", 1000, "a" * 64, "https://ftp/GCST1.h.tsv.gz",
             "/mirror/GCST1.h.tsv.gz-meta.yaml", 800),
        )
        # Intent columns and per-run timing stay out of the manifest.
        header = self.out.read_text(encoding="utf-8").splitlines()[0].split("\t")
        self.assertEqual(
            header,
            ["source_analysis_id", "status", "location", "bytes", "sha256", "source_url",
             "sidecar_location", "sidecar_url", "sidecar_bytes", "error"],
        )
        self.assertEqual(lineage, self.tmp / "acquisition-manifest.meta.yaml")
        document = yaml.safe_load(lineage.read_text(encoding="utf-8"))
        self.assertEqual(document["sha256"], sha256_file(self.out))
        self.assertEqual(
            [(p["role"], p["path"], p["sha256"], p["rows"], p["overrides"]) for p in document["passes"]],
            [("base", str(base), sha256_file(base), 2, 0), ("retry_transient", str(retry), sha256_file(retry), 1, 1)],
        )

    def write_retirements(self, rows: str) -> Path:
        path = self.tmp / "acquisition-retirements.tsv"
        path.write_text("analysis_id\treason\n" + rows, encoding="utf-8")
        return path

    def test_a_retired_analysis_leaves_the_manifest_and_is_recorded(self) -> None:
        """An Analysis that left the candidate table is removed by name, not by silence (#491)."""
        base = self.write_pass("base", [failed("GCST1"), ready("GCST2", "b"), ready("GCST3", "c")])
        retire = self.write_retirements("GCST1\tleft the candidate table in the 2026-11-19 release\n")

        lineage = write_from_passes((AcquisitionPass("base", base),), self.out, retire=retire)

        manifest = load_acquisition_manifest(self.out)
        self.assertEqual([entry.source_analysis_id for entry in manifest.entries], ["GCST2", "GCST3"])
        document = yaml.safe_load(lineage.read_text(encoding="utf-8"))
        self.assertEqual(document["rows"], 2)
        self.assertEqual(document["retired"], {
            "path": str(retire),
            "sha256": sha256_file(retire),
            "analyses": {
                "GCST1": {
                    "reason": "left the candidate table in the 2026-11-19 release",
                    "status": "data_failed",
                    "last_pass": "base",
                },
            },
        })

    def test_a_retirement_table_that_cannot_be_applied_as_written_is_refused(self) -> None:
        base = self.write_pass("base", [ready("GCST1", "a"), ready("GCST2", "b")])
        cases = {
            "an Analysis no pass covers": ("analysis_id\treason\nGCST9\tgone\n", "GCST9"),
            "a repeated Analysis": ("analysis_id\treason\nGCST1\tgone\nGCST1\tgone\n", "GCST1"),
            "a blank reason": ("analysis_id\treason\nGCST1\t \n", "reason"),
            "another header": ("accession\treason\nGCST1\tgone\n", "analysis_id"),
        }
        for name, (text, named) in cases.items():
            with self.subTest(name):
                retire = self.tmp / "acquisition-retirements.tsv"
                retire.write_text(text, encoding="utf-8")
                with self.assertRaises(InventoryError) as raised:
                    write_from_passes((AcquisitionPass("base", base),), self.out, retire=retire)
                self.assertIn(named, str(raised.exception))
                self.assertFalse(self.out.exists(), "nothing is written from a refused table")

    def repair_record(self, **overrides) -> dict:
        return {
            "analysis_id": "GCST1", "fault": "rounded_se", "repair": "se_from_p",
            "source": "PMID 1", "reason": "reviewed", "source_file": "/mirror/original.h.tsv.gz",
            "source_sha256": "a" * 64, "output_file": "/repaired/GCST1.h.tsv.gz",
            "output_sha256": "d" * 64, "output_bytes": 321,
            "repair_tool": "manifest_generation.source_repair", "repair_tool_version": "3",
            **overrides,
        }

    def test_repair_records_supply_the_copy_and_both_checksums(self) -> None:
        base = self.write_pass("base", [ready("GCST1", "a")])
        repairs = self.tmp / "repairs"
        repairs.mkdir()
        record = repairs / "GCST1.repair.json"
        record.write_text(json.dumps(self.repair_record()))
        lineage = write_from_passes((AcquisitionPass("base", base),), self.out, repairs=repairs)
        entry = load_acquisition_manifest(self.out).entry("GCST1")
        self.assertEqual((entry.location, entry.bytes, entry.sha256), ("/repaired/GCST1.h.tsv.gz", 321, "d" * 64))
        self.assertEqual((entry.lineage.original_location, entry.lineage.original_sha256),
                         ("/mirror/original.h.tsv.gz", "a" * 64))
        self.assertEqual((entry.lineage.fault, entry.lineage.repair), ("rounded_se", "se_from_p"))
        self.assertEqual(entry.lineage.reformat_tool, "manifest_generation.source_repair 3")
        document = yaml.safe_load(lineage.read_text())
        self.assertEqual(document["repairs"]["analyses"]["GCST1"]["sha256"], sha256_file(record))

    def test_a_counted_repair_carries_its_parameters_bound_to_the_copy(self) -> None:
        base = self.write_pass("base", [ready("GCST1", "a")])
        repairs = self.tmp / "repairs"
        repairs.mkdir()
        (repairs / "GCST1.repair.json").write_text(json.dumps(self.repair_record(
            fault="effect_written_as_z_over_sqrt_2pq_neff", repair="neff_z_to_log_or",
            case_fraction=0.25, neff_expected=3000.0, neff_observed=3100.0)))
        write_from_passes((AcquisitionPass("base", base),), self.out, repairs=repairs)
        entry = load_acquisition_manifest(self.out).entry("GCST1")
        self.assertEqual((entry.sha256, entry.lineage.repair_parameters),
                         ("d" * 64, {"case_fraction": 0.25, "neff_expected": 3000.0}))

    def test_a_repair_without_an_original_checksum_is_refused(self) -> None:
        base = self.write_pass("base", [ready("GCST1", "a")])
        repairs = self.tmp / "repairs"
        repairs.mkdir()
        (repairs / "GCST1.repair.json").write_text(json.dumps(self.repair_record(source_sha256="")))
        with self.assertRaises(InventoryError) as caught:
            write_from_passes((AcquisitionPass("base", base),), self.out, repairs=repairs)
        self.assertIn("source_sha256", str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_a_repair_of_other_bytes_than_the_winning_download_is_refused(self) -> None:
        base = self.write_pass("base", [ready("GCST1", "a")])
        retry = self.write_pass("retry", [ready("GCST1", "b")])
        repairs = self.tmp / "repairs"
        repairs.mkdir()
        (repairs / "GCST1.repair.json").write_text(json.dumps(self.repair_record()))
        passes = (AcquisitionPass("base", base), AcquisitionPass("retry", retry))
        with self.assertRaises(InventoryError) as caught:
            write_from_passes(passes, self.out, repairs=repairs)
        self.assertIn("a" * 64, str(caught.exception))
        self.assertIn("b" * 64, str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_a_repair_of_a_recorded_panel_fill_of_the_winning_download_is_used(self) -> None:
        base = self.write_pass("base", [ready("GCST1", "a")])
        filled = self.tmp / "filled"
        filled.mkdir()
        fill = {
            "analysis_id": "GCST1", "source_file": "/mirror/GCST1.h.tsv.gz", "source_sha256": "a" * 64,
            "output_file": str(filled / "GCST1.h.tsv.gz"), "output_sha256": "e" * 64,
        }
        (filled / "GCST1.frequency.json").write_text(json.dumps(fill))
        repairs = self.tmp / "repairs"
        repairs.mkdir()
        (repairs / "GCST1.repair.json").write_text(json.dumps(self.repair_record(
            source_file=str(filled / "GCST1.h.tsv.gz"), source_sha256="e" * 64, repair="per_genotype_sd")))
        write_from_passes((AcquisitionPass("base", base),), self.out, repairs=repairs)
        entry = load_acquisition_manifest(self.out).entry("GCST1")
        self.assertEqual(entry.sha256, "d" * 64)
        self.assertEqual(entry.lineage.original_sha256, "e" * 64)

        # A fill of other bytes does not vouch for the repair.
        (filled / "GCST1.frequency.json").write_text(json.dumps(dict(fill, source_sha256="b" * 64)))
        with self.assertRaises(InventoryError):
            write_from_passes((AcquisitionPass("base", base),), self.out, repairs=repairs)

        # A fill written to a relative path names the same file as a repair of its absolute one.
        (filled / "GCST1.frequency.json").write_text(json.dumps(dict(fill, output_file="filled/GCST1.h.tsv.gz")))
        with contextlib.chdir(self.tmp):
            write_from_passes((AcquisitionPass("base", base),), self.out, repairs=repairs)
        self.assertEqual(load_acquisition_manifest(self.out).entry("GCST1").lineage.original_sha256, "e" * 64)

    # -- the splice list (#647): each row at the file the list names ------------------------

    def download(self, analysis_id: str, body: bytes) -> dict[str, str]:
        """A ready pass row whose file is on disk, as the EBI downloader leaves it."""
        mirror = self.tmp / "mirror" / analysis_id / "harmonised"
        mirror.mkdir(parents=True)
        data = mirror / f"1-{analysis_id}-EFO_1.h.tsv.gz"
        data.write_bytes(body)
        return {**ready(analysis_id, "x"), "data_file": str(data), "data_bytes": str(len(body)),
                "sha256": sha256_file(data)}

    def fill(self, row: dict[str, str], body: bytes, **record) -> Path:
        """A panel-filled copy of `row`'s download, with the record ``panel_frequency`` writes beside it."""
        folder = self.tmp / "panel-frequency" / "ebi"
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / f"{row['analysis_id']}.h.tsv.gz"
        out.write_bytes(body)
        (folder / f"{row['analysis_id']}.frequency.json").write_text(json.dumps({
            "analysis_id": row["analysis_id"], "filler_version": 1, "frequency_source": "OGL-00007",
            "panel_id": "OGL-00007", "panel_sha256": "9" * 64, "source_file": row["data_file"],
            "source_sha256": row["sha256"], "output_file": str(out), "output_sha256": sha256_file(out),
            "output_bytes": len(body), **record,
        }))
        return out

    def repaired(self, analysis_id: str, source: Path, body: bytes, **record) -> Path:
        folder = self.tmp / "repaired"
        folder.mkdir(exist_ok=True)
        out = folder / f"{analysis_id}.h.tsv.gz"
        out.write_bytes(body)
        (folder / f"{analysis_id}.repair.json").write_text(json.dumps(self.repair_record(
            analysis_id=analysis_id, fault="effect_on_other_allele", repair="reverse_effects",
            source_file=str(source), source_sha256=sha256_file(source), output_file=str(out),
            output_sha256=sha256_file(out), output_bytes=len(body), **record)))
        return out

    def splice_list(self, rows: list[tuple[str, str, str, Path]]) -> Path:
        """The splice list's columns that matter: id, set, status and the file the study is read from."""
        path = self.tmp / "splice-list.tsv"
        path.write_text("analysis_id\tset\tstatus\tfrequency\tsource_file\n" + "".join(
            f"{a}\t{s}\t{status}\tpanel\t{f}\n" for a, s, status, f in rows), encoding="utf-8")
        return path

    def test_a_splice_list_points_each_study_at_the_file_it_names_with_its_lineage(self) -> None:
        """A panel-filled file, a repair of one, and a download: each row at the list's file (#647)."""
        filled, fixed, plain, off = (self.download(a, f"download {a}".encode())
                                     for a in ("GCST1", "GCST2", "GCST3", "GCST4"))
        base = self.write_pass("base", [filled, fixed, plain, off])
        fill_1 = self.fill(filled, b"filled GCST1")
        fill_2 = self.fill(fixed, b"filled GCST2", fill_gaps=True)
        repair_2 = self.repaired("GCST2", fill_2, b"repaired GCST2")
        held = self.fill(off, b"filled GCST4")
        listed = self.splice_list([
            ("GCST1", "ebi", "in", fill_1), ("GCST2", "ebi", "in", repair_2),
            ("GCST3", "ebi", "in", Path(plain["data_file"])),
            ("GCST4", "ebi", "hold", held),  # not in this splice: its row keeps the download
            ("ieu-a-1", "ieu", "in", self.tmp / "elsewhere.h.tsv.gz"),  # the legacy collection's
        ])

        lineage = write_from_passes((AcquisitionPass("base", base),), self.out, splice_list=listed)

        manifest = load_acquisition_manifest(self.out)
        one, two, three, four = (manifest.entry(a) for a in ("GCST1", "GCST2", "GCST3", "GCST4"))
        self.assertEqual((one.location, one.bytes, one.sha256), (str(fill_1), fill_1.stat().st_size, sha256_file(fill_1)))
        self.assertEqual((one.lineage.original_location, one.lineage.original_sha256, one.lineage.reformat_tool),
                         (filled["data_file"], filled["sha256"], "manifest_generation.panel_frequency 1"))
        self.assertEqual((one.lineage.fault, one.lineage.repair), ("", ""))
        # A repaired copy's original is the fill it was made from, so the panel marker is followed.
        self.assertEqual((two.location, two.sha256), (str(repair_2), sha256_file(repair_2)))
        self.assertEqual((two.lineage.original_location, two.lineage.original_sha256, two.lineage.repair),
                         (str(fill_2), sha256_file(fill_2), "reverse_effects"))
        self.assertEqual((three.location, three.sha256), (plain["data_file"], plain["sha256"]))
        self.assertIsNone(three.lineage)
        self.assertEqual((four.location, four.sha256), (off["data_file"], off["sha256"]))
        # Same sidecar, same download columns: only the file read changes.
        self.assertEqual((one.source_url, one.sidecar_location), ("https://ftp/GCST1.h.tsv.gz", filled["yaml_file"]))

        # eaf_source and the MAF floor follow from the record beside the file read, by the
        # existing rule: wholly filled is the panel's at 1%, gaps filled the ordinary floor.
        self.assertEqual(panel_frequency.panel_fill(Path(one.location), one.sha256),
                         panel_frequency.PanelFill(eaf_source="reference_panel", fill_gaps=False))
        self.assertEqual(panel_frequency.panel_fill(Path(two.lineage.original_location), two.lineage.original_sha256),
                         panel_frequency.PanelFill(eaf_source="reference_panel", fill_gaps=True))

        document = yaml.safe_load(lineage.read_text(encoding="utf-8"))
        recorded = document["splice_list"]
        self.assertEqual((recorded["path"], recorded["sha256"], recorded["studies"]),
                         (str(listed), sha256_file(listed), 3))
        self.assertEqual([s["step"] for s in recorded["derivations"]["GCST2"]], ["panel_frequency", "repair"])
        self.assertEqual(recorded["derivations"]["GCST2"][0]["fill_gaps"], True)
        self.assertEqual(recorded["derivations"]["GCST3"], [])
        self.assertNotIn("GCST4", recorded["derivations"])

    def test_a_fill_of_its_own_column_is_read_from_with_no_panel_frequencies(self) -> None:
        row = self.download("GCST1", b"download")
        base = self.write_pass("base", [row])
        own = self.fill(row, b"own column", frequency_source="source:af")
        write_from_passes((AcquisitionPass("base", base),), self.out,
                          splice_list=self.splice_list([("GCST1", "ebi", "in", own)]))
        entry = load_acquisition_manifest(self.out).entry("GCST1")
        self.assertEqual(entry.location, str(own))
        self.assertIsNone(panel_frequency.panel_fill(Path(entry.location), entry.sha256))

    def test_a_splice_file_that_cannot_be_followed_to_the_kept_download_is_refused(self) -> None:
        row = self.download("GCST1", b"download")
        later = self.download("GCST2", b"download 2")
        base = self.write_pass("base", [row, later])

        def refused(listed: Path, *named: str, passes=None) -> None:
            with self.assertRaises(InventoryError) as caught:
                write_from_passes(passes or (AcquisitionPass("base", base),), self.out, splice_list=listed)
            for text in named:
                self.assertIn(text, str(caught.exception))
            self.assertFalse(self.out.exists(), "nothing is written from a refused splice list")

        fill = self.fill(row, b"filled")
        # The file is not the bytes its record names.
        fill.write_bytes(b"filled, then changed")
        refused(self.splice_list([("GCST1", "ebi", "in", fill)]), "GCST1", str(fill))
        fill = self.fill(row, b"filled")
        # A fill of bytes another pass replaced.
        retry = self.write_pass("retry", [{**row, "sha256": "f" * 64}])
        refused(self.splice_list([("GCST1", "ebi", "in", fill)]), "GCST1", "f" * 64,
                passes=(AcquisitionPass("base", base), AcquisitionPass("retry", retry)))
        # A file no record explains, and a file that is gone.
        stray = self.tmp / "stray.h.tsv.gz"
        stray.write_bytes(b"stray")
        refused(self.splice_list([("GCST2", "ebi", "in", stray)]), "GCST2", "no record")
        refused(self.splice_list([("GCST2", "ebi", "in", self.tmp / "gone.h.tsv.gz")]), "GCST2", "gone.h.tsv.gz")
        # Every file the chain names is hashed, not only the listed one: a download its fill
        # records that is gone, or is no longer the bytes recorded, cannot be reproduced (#647 review).
        download = Path(row["data_file"])
        kept = download.read_bytes()
        download.unlink()
        refused(self.splice_list([("GCST1", "ebi", "in", fill)]), "GCST1", str(download), "is not a file")
        download.write_bytes(b"other bytes at the recorded download")
        refused(self.splice_list([("GCST1", "ebi", "in", fill)]), "GCST1", str(download), "its records claim")
        download.write_bytes(kept)
        # A study no pass acquired, and one listed twice.
        refused(self.splice_list([("GCST9", "ebi", "in", fill)]), "GCST9")
        refused(self.splice_list([("GCST1", "ebi", "in", fill), ("GCST1", "ebi", "in", fill)]), "GCST1", "twice")

    def test_the_command_takes_a_splice_list_beside_the_repairs_of_replaced_studies(self) -> None:
        """A replacement's repaired copy is not on the splice list: --repairs names it (#647)."""
        row, replaced = self.download("GCST1", b"download"), self.download("GCST2", b"published")
        base = self.write_pass("base", [row, replaced])
        listed = self.splice_list([("GCST1", "ebi", "in", self.fill(row, b"filled"))])
        repaired = self.repaired("GCST2", Path(replaced["data_file"]), b"repaired published")
        repairs = self.tmp / "repairs"
        repairs.mkdir()
        shutil.copy(repaired.with_name("GCST2.repair.json"), repairs)
        self.assertEqual(main(["--pass", f"base={base}", "--splice-list", str(listed), "--repairs", str(repairs),
                               "--out", str(self.out), "--workers", "2"]), 0)
        manifest = load_acquisition_manifest(self.out)
        self.assertEqual(manifest.entry("GCST1").lineage.reformat_tool, "manifest_generation.panel_frequency 1")
        self.assertEqual((manifest.entry("GCST2").location, manifest.entry("GCST2").lineage.repair),
                         (str(repaired), "reverse_effects"))
        # A study both name must be named at one file.
        both = self.splice_list([("GCST1", "ebi", "in", self.fill(row, b"filled")),
                                 ("GCST2", "ebi", "in", Path(replaced["data_file"]))])
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["--pass", f"base={base}", "--splice-list", str(both), "--repairs", str(repairs),
                         "--out", str(self.out)])
        self.assertEqual(code, 1)
        self.assertIn("different files for GCST2", err.getvalue())

    def test_the_current_decision_chooses_each_repair_not_the_records_on_disk(self) -> None:
        """A withdrawn repair's copy is left for the original; a decided one must be there (#647 review)."""
        floor, fixed, listed_id = (self.download(a, f"download {a}".encode()) for a in ("GCST1", "GCST2", "GCST3"))
        base = self.write_pass("base", [floor, fixed, listed_id])
        repairs = self.tmp / "repairs"
        repairs.mkdir()
        for row in (floor, fixed):
            copy = self.repaired(row["analysis_id"], Path(row["data_file"]), f"repaired {row['analysis_id']}".encode())
            shutil.copy(copy.with_name(f"{row['analysis_id']}.repair.json"), repairs)
        listed_copy = self.repaired("GCST3", self.fill(listed_id, b"filled GCST3"), b"repaired GCST3")
        listed = self.splice_list([("GCST3", "ebi", "in", listed_copy)])
        replacements = self.tmp / "replacements.tsv"
        replacements.write_text("analysis_id\tfault\nGCST1\tmaf_floor_moved\nGCST2\teffect_on_other_allele\n",
                                encoding="utf-8")
        decisions = self.tmp / "effect-scale-decisions.tsv"

        def decide(**repairs_by_id: str) -> None:
            decisions.write_text("analysis_id\tscale\trepair\n" + "".join(
                f"{a}\tsd\t{r}\n" for a, r in repairs_by_id.items()), encoding="utf-8")

        def run(**kwargs):
            return write_from_passes((AcquisitionPass("base", base),), self.out, repairs=repairs,
                                     splice_list=listed, replacements=replacements, effect_scale_decisions=decisions,
                                     **kwargs)

        # GCST1's repair was withdrawn: its replacement reads the original download, and the
        # copy left on disk is recorded as unused.
        decide(GCST1="", GCST2="reverse_effects", GCST3="reverse_effects")
        sidecar = yaml.safe_load(run().read_text(encoding="utf-8"))
        manifest = load_acquisition_manifest(self.out)
        self.assertEqual((manifest.entry("GCST1").location, manifest.entry("GCST1").lineage),
                         (floor["data_file"], None))
        self.assertEqual(manifest.entry("GCST2").lineage.repair, "reverse_effects")
        self.assertEqual(manifest.entry("GCST3").location, str(listed_copy))
        self.assertIn("GCST1", sidecar["unused_repairs"])

        # A decision made after the list was drawn: the list names GCST4's fill, and the owner
        # has since decided its repair, whose copy of exactly that fill is read instead.
        later = self.download("GCST4", b"download GCST4")
        base = self.write_pass("base", [floor, fixed, listed_id, later])
        later_fill = self.fill(later, b"filled GCST4")
        later_copy = self.repaired("GCST4", later_fill, b"repaired GCST4")
        shutil.copy(later_copy.with_name("GCST4.repair.json"), repairs)
        listed = self.splice_list([("GCST3", "ebi", "in", listed_copy), ("GCST4", "ebi", "in", later_fill)])
        self.out.unlink()
        decide(GCST1="", GCST2="reverse_effects", GCST3="reverse_effects", GCST4="reverse_effects")
        sidecar = yaml.safe_load(run().read_text(encoding="utf-8"))
        four = load_acquisition_manifest(self.out).entry("GCST4")
        self.assertEqual((four.location, four.lineage.repair, four.lineage.original_location),
                         (str(later_copy), "reverse_effects", str(later_fill)))
        self.assertIn("GCST4", sidecar["decided_repairs_followed"])
        listed = self.splice_list([("GCST3", "ebi", "in", listed_copy)])

        for decided, expected in (
            ({"GCST1": "", "GCST2": "se_from_p", "GCST3": "reverse_effects"}, "GCST2"),  # another repair decided
            ({"GCST1": "", "GCST2": "reverse_effects", "GCST3": ""}, "GCST3"),  # the list's copy, no longer decided
            ({"GCST1": "se_from_p", "GCST2": "reverse_effects", "GCST3": "reverse_effects"}, "GCST1"),
        ):
            with self.subTest(decided=decided):
                self.out.unlink(missing_ok=True)
                decide(**decided)
                if expected == "GCST1":
                    (repairs / "GCST1.repair.json").unlink()  # decided, and no copy of it to read
                with self.assertRaises(InventoryError) as caught:
                    run()
                self.assertIn(expected, str(caught.exception))
                self.assertFalse(self.out.exists())

    def test_a_later_pass_may_not_regress_a_ready_analysis(self) -> None:
        base = self.write_pass("base", [ready("GCST1", "a")])
        retry = self.write_pass("retry", [failed("GCST1")])
        with self.assertRaises(InventoryError) as caught:
            write_from_passes((AcquisitionPass("base", base), AcquisitionPass("retry", retry)), self.out)
        self.assertIn("GCST1", str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_the_command_retires_what_its_table_names(self) -> None:
        base = self.write_pass("base", [ready("GCST1", "a"), ready("GCST2", "b")])
        retire = self.write_retirements("GCST2\tleft the candidate table\n")

        code = main(["--pass", f"base={base}", "--retire", str(retire), "--out", str(self.out)])

        self.assertEqual(code, 0)
        manifest = load_acquisition_manifest(self.out)
        self.assertEqual([entry.source_analysis_id for entry in manifest.entries], ["GCST1"])

    def test_the_command_names_its_own_flag_in_errors(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["--pass", "no-equals-sign", "--out", str(self.out)])
        self.assertEqual(code, 1)
        self.assertIn("--pass expects ROLE=PATH", err.getvalue())

    def test_a_pass_with_a_duplicate_or_unknown_row_is_refused(self) -> None:
        duplicate = self.write_pass("dup", [ready("GCST1", "a"), ready("GCST1", "b")])
        with self.assertRaises(InventoryError) as caught:
            read_acquisition_pass(duplicate)
        self.assertIn("duplicate analysis_id: GCST1", str(caught.exception))
        unknown = self.write_pass("unknown", [{**ready("GCST1", "a"), "status": "teleported"}])
        with self.assertRaises(InventoryError) as caught:
            read_acquisition_pass(unknown)
        self.assertIn("unknown readiness status: teleported", str(caught.exception))


class FreezeInputsTest(unittest.TestCase):
    """The ordered ``{role, path}`` passes a config or the command line declares (moved from #151's tests, #347)."""

    CONFIG = Path("config.yaml")

    def test_preserves_the_declared_order(self) -> None:
        passes = parse_freeze_inputs(
            [{"role": "rescue", "path": "/m/rescue.tsv"}, {"role": "base", "path": "/m/base.tsv"}],
            self.CONFIG,
        )
        self.assertEqual([entry.role for entry in passes], ["rescue", "base"])
        self.assertEqual(passes[0].path, Path("/m/rescue.tsv"))
        self.assertEqual(passes[1].path, Path("/m/base.tsv"))

    def test_rejects_an_empty_pass_list(self) -> None:
        with self.assertRaises(PreflightConfigError) as caught:
            parse_freeze_inputs([], self.CONFIG)
        self.assertIn("non-empty ordered list", str(caught.exception))

    def test_rejects_a_duplicate_role(self) -> None:
        with self.assertRaises(PreflightConfigError) as caught:
            parse_freeze_inputs(
                [{"role": "base", "path": "/m/a.tsv"}, {"role": "base", "path": "/m/b.tsv"}], self.CONFIG
            )
        self.assertIn("declares role 'base' twice", str(caught.exception))

    def test_rejects_an_entry_missing_role_or_path(self) -> None:
        for entry in (
            {"path": "somewhere.tsv"},
            {"role": "base"},
            {"role": "", "path": "somewhere.tsv"},
            {"role": "base", "path": ""},
        ):
            with self.subTest(entry=entry):
                with self.assertRaises(PreflightConfigError) as caught:
                    parse_freeze_inputs([entry], self.CONFIG)
                self.assertIn("non-empty 'role' and 'path'", str(caught.exception))

    def test_rejects_a_non_mapping_entry(self) -> None:
        with self.assertRaises(PreflightConfigError) as caught:
            parse_freeze_inputs(["base-manifest.tsv"], self.CONFIG)
        self.assertIn("is not a mapping", str(caught.exception))

    def test_command_line_passes_keep_their_order_and_refuse_a_repeated_role(self) -> None:
        passes = parse_pass_arguments(["rescue=/m/r.tsv", "base=/m/b.tsv"], flag="--pass")
        self.assertEqual([(entry.role, entry.path) for entry in passes],
                         [("rescue", Path("/m/r.tsv")), ("base", Path("/m/b.tsv"))])
        with self.assertRaises(PreflightConfigError) as caught:
            parse_pass_arguments(["base=/m/a.tsv", "base=/m/b.tsv"], flag="--pass")
        self.assertIn("--pass declares role 'base' twice", str(caught.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
