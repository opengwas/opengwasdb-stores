#!/usr/bin/env python3
"""The downloader of GWAS Catalog original files, against a stand-in for curl.

Run from the repository root:
    python3 tests/download-originals/test_download_originals.py
"""

from __future__ import annotations

import gzip
import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from manifest_generation.acquisition_manifest import load_acquisition_manifest
from manifest_generation.providers.gwas_catalog import download_originals
from manifest_generation.providers.gwas_catalog.download_originals import listed_file, main, study_directory

FIRST, SECOND = gzip.compress(b"first file", mtime=0), gzip.compress(b"second file", mtime=0)
PATTERN = r"{id}_buildGRCh38\.tsv\.gz"


class FakeEbi:
    """Answers curl from a dictionary of URL to bytes; anything else is a 404."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.downloads: list[str] = []

    def __call__(self, *arguments: str) -> subprocess.CompletedProcess:
        url = arguments[-1]
        if url not in self.files:
            return subprocess.CompletedProcess(arguments, 22, "", "curl: (22) The requested URL returned error: 404")
        if "-o" not in arguments:
            return subprocess.CompletedProcess(arguments, 0, self.files[url].decode(), "")
        self.downloads.append(url)
        part = Path(arguments[arguments.index("-o") + 1])
        have = part.read_bytes() if part.is_file() else b""
        part.write_bytes(have + self.files[url][len(have):])
        return subprocess.CompletedProcess(arguments, 0, "", "")


class DownloadOriginalsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.table = self.tmp / "table.tsv"
        columns = ("source_analysis_id", "source_trait_label", "study_design", "store_key")
        self.table.write_text("\n".join("\t".join(line) for line in (
            columns,
            ("GCST90032172", "one", "quantitative", "mine"),
            ("GCST90033001", "two", "quantitative", "mine"),
            ("GCST000001", "not asked for", "quantitative", "other"),
        )) + "\n")
        self.ebi = FakeEbi({})
        self.add("GCST90032172", FIRST)
        self.add("GCST90033001", SECOND)
        for target, new in (("_curl", self.ebi), ("time", mock.Mock())):
            patch = mock.patch.object(download_originals, target, new)
            patch.start()
            self.addCleanup(patch.stop)

    def add(self, accession: str, body: bytes, md5: str | None = None) -> str:
        base = download_originals.ROOT_URL + study_directory(accession)
        name = f"{accession}_buildGRCh38.tsv.gz"
        digest = md5 or hashlib.md5(body).hexdigest()
        self.ebi.files[base + "md5sum.txt"] = f"{'0' * 32} {name}-meta.yaml\n{digest} {name}\n".encode()
        self.ebi.files[base + name] = body
        self.ebi.files[base + name + "-meta.yaml"] = b"genome_assembly: GRCh38\n"
        return base + name

    def run_main(self, *more: str) -> int:
        return main([*more,
            "--source-metadata-table", str(self.table), "--store-key", "mine", "--pattern", PATTERN,
            "--out-dir", str(self.tmp / "raw"), "--out", str(self.tmp / "originals.tsv"), "--min-free-tb", "0",
        ])

    def rows(self):
        return {e.source_analysis_id: e for e in load_acquisition_manifest(self.tmp / "originals.tsv").entries}

    def test_it_downloads_the_groups_studies_and_records_them(self) -> None:
        self.assertEqual(self.run_main(), 0)
        rows = self.rows()
        self.assertEqual(set(rows), {"GCST90032172", "GCST90033001"})
        entry = rows["GCST90032172"]
        self.assertTrue(entry.ready)
        self.assertEqual(Path(entry.location).read_bytes(), FIRST)
        self.assertEqual(entry.sha256, hashlib.sha256(FIRST).hexdigest())
        self.assertTrue(Path(entry.sidecar_location).is_file())

    def test_a_second_run_downloads_nothing_and_a_part_file_continues(self) -> None:
        self.run_main()
        whole = Path(self.rows()["GCST90033001"].location)
        whole.with_name(whole.name + ".part").write_bytes(SECOND[:6])
        whole.unlink()
        self.ebi.downloads.clear()
        self.assertEqual(self.run_main(), 0)
        self.assertEqual([url.rsplit("/", 1)[1] for url in self.ebi.downloads], [whole.name])
        self.assertEqual(whole.read_bytes(), SECOND)

    def test_checksums_come_from_a_copy_of_ebis_tree(self) -> None:
        """With the files there already, no request is made; a study the copy lacks is failed, not fetched."""
        self.run_main()
        for url in [url for url in self.ebi.files if url.endswith("md5sum.txt")]:
            copy = self.tmp / "md5" / url.removeprefix(download_originals.ROOT_URL)
            copy.parent.mkdir(parents=True)
            copy.write_bytes(self.ebi.files[url])
        self.ebi.files.clear()
        self.assertEqual(self.run_main("--md5sums", str(self.tmp / "md5")), 0)
        copy.write_text("0" * 32 + " " + copy.parent.name + "_buildGRCh38.tsv.gz\n")
        self.assertEqual(self.run_main("--md5sums", str(self.tmp / "md5")), 1)
        copy.write_bytes(b"\xff")
        self.assertEqual(self.run_main("--md5sums", str(self.tmp / "md5")), 1)
        copy.unlink()
        self.assertEqual(self.run_main("--md5sums", str(self.tmp / "md5")), 1)
        self.assertEqual(sum(entry.ready for entry in self.rows().values()), 1)

    def test_bytes_that_are_not_ebis_are_never_ready(self) -> None:
        url = self.add("GCST90032172", b"damaged", md5="f" * 32)
        self.assertEqual(self.run_main(), 1)
        entry = self.rows()["GCST90032172"]
        self.assertFalse(entry.ready)
        self.assertIn("md5", entry.error)
        self.assertEqual(self.ebi.downloads.count(url), 3)
        self.assertFalse(list((self.tmp / "raw").rglob("GCST90032172_buildGRCh38.tsv.gz")))

    def test_a_file_truncated_at_ebi_is_never_ready(self) -> None:
        self.add("GCST90032172", FIRST[:-9])
        self.assertEqual(self.run_main(), 1)
        entry = self.rows()["GCST90032172"]
        self.assertFalse(entry.ready)
        self.assertIn("does not decompress", entry.error)

    def test_a_study_with_no_matching_file_is_recorded_with_the_reason(self) -> None:
        base = download_originals.ROOT_URL + study_directory("GCST90032172")
        self.ebi.files[base + "md5sum.txt"] = b"0" * 32 + b" another.tsv.gz\n"
        self.assertEqual(self.run_main(), 1)
        self.assertIn("0 files in md5sum.txt", self.rows()["GCST90032172"].error)

    def test_a_file_ebi_lists_and_does_not_serve_fails_at_once(self) -> None:
        url = download_originals.ROOT_URL + study_directory("GCST90032172") + "GCST90032172_buildGRCh38.tsv.gz"
        del self.ebi.files[url]
        self.assertEqual(self.run_main(), 1)
        self.assertIn("404", self.rows()["GCST90032172"].error)

    def test_the_disk_floor_stops_fetching_and_keeps_what_is_there(self) -> None:
        self.run_main()
        whole = Path(self.rows()["GCST90033001"].location)
        whole.unlink()
        full = mock.Mock(free=-1)
        with mock.patch.object(download_originals.shutil, "disk_usage", return_value=full):
            self.assertEqual(self.run_main(), 1)
        self.assertTrue(self.rows()["GCST90032172"].ready)
        self.assertIn("free", self.rows()["GCST90033001"].error)

    def test_a_group_with_no_study_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--source-metadata-table", str(self.table), "--store-key", "mine", "--store-key", "mien",
                  "--pattern", PATTERN, "--out-dir", str(self.tmp), "--out", str(self.tmp / "o.tsv")])

    def test_ebis_directories(self) -> None:
        self.assertEqual(study_directory("GCST90032172"), "GCST90032001-GCST90033000/GCST90032172/")
        self.assertEqual(study_directory("GCST90033000"), "GCST90032001-GCST90033000/GCST90033000/")
        self.assertEqual(study_directory("GCST005806"), "GCST005001-GCST006000/GCST005806/")

    def test_the_sidecar_is_not_the_data_file(self) -> None:
        text = f"{'a' * 32} X_buildGRCh38.tsv.gz-meta.yaml\n{'b' * 32}  X_buildGRCh38.tsv.gz\n"
        self.assertEqual(listed_file(text, PATTERN, "X"), ("b" * 32, "X_buildGRCh38.tsv.gz"))


if __name__ == "__main__":
    unittest.main()
