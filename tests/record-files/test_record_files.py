#!/usr/bin/env python3
"""A record's table over the limit is stored zipped, and nothing read from it changes (ADR 0048).

Run from the repository root:
    python3 tests/record-files/test_record_files.py
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import inspect
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from opengwasdb.model import analyses as opengwasdb_analyses

from curation import gap_scan
from manifest_generation.acquisition_manifest import load_acquisition_manifest, pass_lineage_path
from manifest_generation.connector_tsv import FreezeError
from manifest_generation.freeze import (
    freeze, frozen_paths, load_collection_intent, load_frozen_connectors, write_frozen_inventory,
)
from manifest_generation.inventory import freeze_release
from manifest_generation.concordance_sampling import write_sample_manifest
from manifest_generation.providers.besd.acquire import AcquisitionError, acquire
from manifest_generation.providers.eqtlgen.subset_besd import probe_ids_from_analyses
from manifest_generation.providers.opengwas.splice_tables import analyses_history
from manifest_generation.providers.ukb_b import build_rescale_table
from manifest_generation.selection import Selection
from manifest_generation.source_inventory import read_inventory
from ogstores import bundle, correction_review, increment, manifest, paths, publish_correction, record_files, resources

REPO_ROOT = paths.REPO_ROOT
#: A small registered bundle with sidecars, so the fixture is a real record.
STORE_ID = "OGS-00033"
TEXT = "analysis_id\ttrait\nA1\tone\u2028line\nA2\ttwo\r\n"


def zip_tables(root: Path) -> list[Path]:
    """Zip every table under `root`, as a record of large tables would hold them."""
    with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", 0):
        return [
            record_files.write_text(path, path.read_bytes().decode("utf-8")) for path in sorted(root.rglob("*.tsv"))
        ]


class Scratch(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)


class OneFileTests(Scratch):
    def both(self) -> tuple[Path, Path]:
        small, large = self.root / "small.tsv", self.root / "large.tsv"
        record_files.write_text(small, TEXT)
        with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", 10):
            record_files.write_text(large, TEXT)
        return small, large

    def test_the_size_of_the_text_decides_the_form(self) -> None:
        path, data = self.root / "t.tsv", TEXT.encode("utf-8")
        with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", len(data)):
            self.assertEqual(record_files.write_text(path, TEXT), path)
            self.assertEqual(path.read_bytes(), data)
            # One byte more is over the limit; the plain form goes.
            self.assertEqual(record_files.write_text(path, TEXT + "x"), self.root / "t.tsv.gz")
            self.assertEqual(os.listdir(self.root), ["t.tsv.gz"])
            self.assertEqual(record_files.write_text(path, TEXT), path)
            self.assertEqual(os.listdir(self.root), ["t.tsv"])

    def test_only_a_table_or_an_inventorys_provenance_is_ever_zipped(self) -> None:
        with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", 0):
            kept = [record_files.write_text(self.root / n, "a: 1\n").name for n in (
                "build.yaml", "not_imputed.json", "s.meta.yaml", "analyses.tsv")]
        self.assertEqual(kept, ["build.yaml", "not_imputed.json", "s.meta.yaml.gz", "analyses.tsv.gz"])

    def test_both_forms_read_alike_by_either_name(self) -> None:
        small, large = self.both()
        self.assertTrue((self.root / "large.tsv.gz").is_file() and not large.exists())
        for name in (large, self.root / "large.tsv.gz"):
            self.assertEqual(record_files.read_bytes(name), small.read_bytes())
            self.assertEqual(record_files.read_text(name), small.read_text(encoding="utf-8"))
            self.assertEqual(record_files.digest(name), (
                hashlib.sha256(small.read_bytes()).hexdigest(), small.stat().st_size))
            with record_files.open_text(name) as packed, small.open(newline="", encoding="utf-8") as text:
                self.assertEqual(list(csv.reader(packed, delimiter="\t")), list(csv.reader(text, delimiter="\t")))

    def test_the_zipped_bytes_depend_on_the_text_alone(self) -> None:
        with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", 0):
            one = record_files.write_text(self.root / "a.tsv", TEXT).read_bytes()
            os.utime(self.root / "a.tsv.gz", (0, 0))
            two = record_files.write_text(self.root / "b.tsv", TEXT).read_bytes()
        self.assertEqual(one, two)

    def test_both_forms_at_once_are_refused_and_a_missing_file_keeps_its_plain_name(self) -> None:
        path = self.root / "t.tsv"
        self.assertEqual(record_files.stored(path), path)
        with self.assertRaises(FileNotFoundError):
            record_files.read_text(path)
        path.write_text(TEXT, encoding="utf-8")
        (self.root / "t.tsv.gz").write_bytes(gzip.compress(TEXT.encode("utf-8")))
        with self.assertRaisesRegex(record_files.RecordFileError, "both plain and zipped"):
            record_files.read_text(path)

    def test_a_write_that_fails_or_stops_part_way_loses_nothing(self) -> None:
        path, old = self.root / "t.tsv", "old\n"
        record_files.write_text(path, old)
        with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", 0):
            with mock.patch.object(record_files.os, "replace", side_effect=OSError("full")), self.assertRaises(OSError):
                record_files.write_text(path, TEXT)
            self.assertEqual((os.listdir(self.root), path.read_text(encoding="utf-8")), (["t.tsv"], old))
            # Stopped after the new form is in place and before the old one goes: refused, then written again.
            with mock.patch.object(Path, "unlink", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                record_files.write_text(path, TEXT)
            with self.assertRaises(record_files.RecordFileError):
                record_files.read_text(path)
            record_files.write_text(path, TEXT)
        self.assertEqual(record_files.read_bytes(path), TEXT.encode("utf-8"))

    def test_two_writers_on_either_side_of_the_limit_leave_one_file(self) -> None:
        path, texts = self.root / "t.tsv", ("small\n", "large\n" * 9)
        real, first_in = os.replace, threading.Event()

        def replace(source: str, target: str) -> None:
            real(source, target)
            if not first_in.is_set():  # the first writer waits here, before it removes the other form
                first_in.set()
                threading.Event().wait(0.3)

        with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", 20), \
                mock.patch.object(record_files.os, "replace", side_effect=replace):
            writers = [threading.Thread(target=record_files.write_text, args=(path, text)) for text in texts]
            writers[0].start()
            first_in.wait()
            writers[1].start()
            for writer in writers:
                writer.join()
        self.assertEqual(os.listdir(self.root), ["t.tsv.gz"])
        self.assertEqual(record_files.read_text(path), texts[1])
        with mock.patch.object(record_files.fcntl, "flock", side_effect=OSError("no locks")), self.assertRaises(OSError):
            record_files.write_text(path, texts[0])
        # The record is as it was. The lock file stays, since another writer may hold it, until the next write.
        self.assertEqual(sorted(os.listdir(self.root)), [".t.tsv.lock", "t.tsv.gz"])
        record_files.write_text(path, texts[1])  # the usual limit again, so plain
        self.assertEqual(os.listdir(self.root), ["t.tsv"])

    def test_a_lock_file_removed_by_its_holder_is_not_taken_for_the_lock(self) -> None:
        path, order, waiting = self.root / "t.tsv", [], threading.Event()
        real = record_files.fcntl.flock

        def flock(held: object, how: int) -> None:
            if threading.current_thread() is not threading.main_thread():
                waiting.set()  # it has opened the lock file the first holder is about to remove
            real(held, how)

        def second() -> None:
            with record_files.exclusive(f"{path}.gz"):
                order.append(list(self.root.iterdir()))

        with mock.patch.object(record_files.fcntl, "flock", side_effect=flock):
            with record_files.exclusive(path):
                other = threading.Thread(target=second)
                other.start()
                waiting.wait()
                order.append("first")
                with self.assertRaises(BlockingIOError), record_files.exclusive(path, wait=False):
                    pass
            other.join()
        self.assertEqual(order, ["first", [self.root / ".t.tsv.lock"]])
        self.assertEqual(os.listdir(self.root), [])

    def test_every_other_reader_of_a_named_table_finds_the_zipped_one(self) -> None:
        table = self.root / "stores" / "analyses.tsv"
        added = table.parent / "increments" / "0001" / "analyses.tsv"
        for path in (table, added):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("analysis_id\nA1\n", encoding="utf-8")
        zip_tables(self.root)
        self.assertEqual(probe_ids_from_analyses(table), ["A1"])
        self.assertEqual(build_rescale_table.read(added), [{"analysis_id": "A1"}])
        # Every Analysis of the registered table came from the Increment, so none is an original member.
        with mock.patch.object(build_rescale_table, "tables", return_value={}) as tables:
            build_rescale_table.main(["--registered", str(table), "--out", str(self.root)])
        self.assertEqual(tables.call_args.args[-1], [])
        write_sample_manifest([], self.root / "s.tsv", self.root / "s.yaml", table, "s")
        self.assertIn(f"path: {table}\n", (self.root / "s.yaml").read_text(encoding="utf-8"))
        with self.assertRaisesRegex(AcquisitionError, "analyses.tsv exists: a recorded acquisition"):
            acquire([], self.root / "besd", table, source_url="u")
        built = manifest.materialise_build_manifest(
            record_files.stored(table), self.root / "b.tsv", self.root / "b.json")
        self.assertEqual(built.to_dict()["source_manifest"], str(table))

    def test_git_history_is_read_in_the_form_each_revision_held(self) -> None:
        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                           check=True, capture_output=True)

        git("init", "-q")
        table = self.root / "analyses.tsv"
        for text, limit in (("analysis_id\nA\n", 99), ("analysis_id\nA\nB\n", 0)):
            with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", limit):
                record_files.write_text(table, text)
            git("add", "-A")
            git("commit", "-qm", "x")
        self.assertEqual(record_files.read_text_at(self.root, "HEAD~1", "analyses.tsv"), "analysis_id\nA\n")
        self.assertEqual([list(r) for r in analyses_history(record_files.stored(table))], [["A"], ["A", "B"]])
        table.write_text("analysis_id\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "both")
        with self.assertRaises(record_files.RecordFileError):
            record_files.read_text_at(self.root, "HEAD", "analyses.tsv")
        with self.assertRaises(FileNotFoundError):
            record_files.read_text_at(self.root, "HEAD", "other.tsv")

    def test_a_reader_that_opens_the_path_itself_gets_plain_text(self) -> None:
        small, large = self.both()
        self.assertEqual(
            record_files.read_with(opengwasdb_analyses.read_analyses, large), opengwasdb_analyses.read_analyses(small))


class BundleTests(Scratch):
    """A real bundle with every table zipped says what the plain one says."""

    def setUp(self) -> None:
        super().setUp()
        for form in ("plain", "zipped"):
            shutil.copytree(REPO_ROOT / "stores" / STORE_ID, self.root / form / STORE_ID)
        self.zipped = zip_tables(self.root / "zipped")
        self.assertGreater(len(self.zipped), 3)
        self.bundles = [bundle.load(STORE_ID, registry_root=self.root / form) for form in ("plain", "zipped")]

    def test_the_contract_membership_and_build_manifest_are_the_same(self) -> None:
        plain, packed = self.bundles
        self.assertEqual(packed.analyses_path.name, "analyses.tsv.gz")
        self.assertEqual(bundle.check(packed), bundle.check(plain))
        self.assertEqual(bundle.membership_ids(packed), bundle.membership_ids(plain))
        made = []
        for b in self.bundles:
            out = b.root.parent / "work"
            manifest.materialise_build_manifest(b.analyses_path, out / "analyses.tsv", out / "exclusions.json")
            self.assertTrue(manifest.build_manifest_is_current(
                b.analyses_path, out / "analyses.tsv", out / "exclusions.json"))
            made.append((out / "analyses.tsv").read_bytes())
        self.assertEqual(*made)

    def test_trait_curation_reads_a_bundle_by_its_folder_or_its_plain_name(self) -> None:
        plain, packed = self.bundles
        expected = gap_scan.read_analyses(gap_scan.resolve_manifest_path(plain.root))
        for given in (packed.root, packed.root / "analyses.tsv", packed.analyses_path):
            self.assertEqual(gap_scan.read_analyses(gap_scan.resolve_manifest_path(given)), expected)

    def test_an_effect_scale_correction_refuses_a_zipped_bundle_first(self) -> None:
        correction_review.require_plain_rows(self.bundles[0])
        with self.assertRaisesRegex(correction_review.CorrectionReviewRefused, "zipped"):
            correction_review.require_plain_rows(self.bundles[1])
        # Before the staged release is sealed, which changes its files' modes.
        source = inspect.getsource(publish_correction)
        self.assertLess(source.index("require_plain_rows(b)"), source.index("release_identity.seal(staged)"))

    def test_a_defect_in_a_zipped_sidecar_is_found(self) -> None:
        packed = self.bundles[1]
        path = packed.root / bundle.QUALITY_CHECKS_SIDECAR
        lines = record_files.read_text(path).split("\n")
        with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", 0):
            record_files.write_text(path, "\n".join([lines[0], *lines[2:]]))
        self.assertTrue(any("quality_checks" in e for e in bundle.check(packed)))

    def test_a_table_held_in_both_forms_is_an_error_even_if_nothing_reads_it(self) -> None:
        (self.bundles[0].root / "sidecars" / "unread.tsv").write_text("a\n", encoding="utf-8")
        (self.bundles[0].root / "sidecars" / "unread.tsv.gz").write_bytes(gzip.compress(b"a\n"))
        self.assertTrue(any("unread.tsv.gz" in e for e in bundle.check(self.bundles[0])))

    def test_recorded_regions_are_carried_and_staged_as_plain_text(self) -> None:
        packed = self.bundles[1].root
        with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", 0):
            record_files.write_text(packed / bundle.SPARSE_REGIONS_SIDECAR, "region_id\tchrom\n1\t2\n")
        loaded, staged = bundle.load(STORE_ID, registry_root=packed.parent), self.root / "regions.tsv"
        self.assertEqual(loaded.sparse_regions_path, packed / f"{bundle.SPARSE_REGIONS_SIDECAR}.gz")
        resources.stage_regions_table(loaded, staged)
        self.assertEqual(staged.read_bytes(), b"region_id\tchrom\n1\t2\n")
        self.assertTrue(resources.staged_regions_is_current(loaded, staged))

    def test_an_increments_acceptance_digest_and_fold_inputs_do_not_change(self) -> None:
        digests = []
        for b in self.bundles:
            (b.root / increment.INCREMENT_FILE).write_text("reason: x\n", encoding="utf-8")
            digests.append(increment.content_sha256(b.root))
        self.assertEqual(*digests)
        plain, packed = (increment._sidecar_paths(b.root) for b in self.bundles)
        self.assertEqual(list(plain), list(packed))
        for name in plain:
            self.assertEqual(increment._lines(plain[name]), increment._lines(packed[name]))


class FrozenInventoryTests(Scratch):
    def test_a_zipped_snapshot_records_and_loads_what_a_plain_one_does(self) -> None:
        source = REPO_ROOT / "resources/generators/interval-blood-cis-eqtl/connectors"
        table, acquired = (next(source.glob(f"*.{kind}.tsv")) for kind in ("source-metadata", "acquisition-manifest"))
        found = []
        for form, limit in (("plain", record_files.ZIP_ABOVE_BYTES), ("zipped", 0)):
            out = self.root / form
            out.mkdir()
            with mock.patch.object(record_files, "ZIP_ABOVE_BYTES", limit):
                frozen = freeze(
                    snapshot_id="s", source_collection_id="c", metadata_table=table, acquisition_manifest=acquired,
                    selection=Selection(form="all"), frozen_at="2027-01-02T00:00:00Z",
                )
                where = frozen_paths(out, "s")
                digest = write_frozen_inventory(frozen, where.inventory, where.provenance)
            self.assertEqual([p.exists() for p in where.all], [form == "plain"] * 4)
            connectors = load_frozen_connectors(where.provenance)
            found.append((
                digest, record_files.read_text(where.provenance), read_inventory(where.inventory),
                [(c.sha256, c.bytes, c.rows) for c in connectors],
                load_collection_intent(where.provenance).analysis_ids,
            ))
        self.assertEqual(*found)
        changed = record_files.stored(where.acquisition_manifest)
        changed.write_bytes(gzip.compress(gzip.decompress(changed.read_bytes()) + b"\n"))
        with self.assertRaisesRegex(FreezeError, "edited after the freeze"):
            load_frozen_connectors(where.provenance)


    def test_a_connector_given_by_its_stored_name_is_recorded_by_its_plain_one(self) -> None:
        source = next((REPO_ROOT / "resources/generators/interval-blood-cis-sqtl/connectors").glob("*.tsv.gz"))
        self.assertEqual(pass_lineage_path(source), pass_lineage_path(record_files.plain(source)))
        self.assertEqual(load_acquisition_manifest(source).path, record_files.plain(source))

    def test_a_partial_freeze_of_zipped_files_is_not_taken_for_an_unused_snapshot(self) -> None:
        (self.root / "s.acquisition-manifest.tsv.gz").write_bytes(gzip.compress(b"x\n"))
        config = mock.Mock(inventory_directory=self.root, inventory_snapshot_id="s")
        with self.assertRaisesRegex(FreezeError, "never overwritten"):
            freeze_release(config)


class RepositoryTests(unittest.TestCase):
    def test_every_committed_record_file_is_in_the_form_its_size_asks_for(self) -> None:
        listed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard",
             "stores", "resources/inventories", "resources/generators"],
            check=True, capture_output=True, text=True).stdout.split("\0")
        wrong = []
        for name in filter(None, listed):
            path = REPO_ROOT / name
            if not path.is_file() or not name.removesuffix(record_files.ZIPPED_SUFFIX).endswith((".tsv", ".meta.yaml")):
                continue
            size = record_files.digest(path)[1] if name.endswith(record_files.ZIPPED_SUFFIX) else path.stat().st_size
            if name.endswith(record_files.ZIPPED_SUFFIX) != (size > record_files.ZIP_ABOVE_BYTES):
                wrong.append(name)
        self.assertEqual(wrong, [], "run `python -m ogstores.record_files <file>` on each")


if __name__ == "__main__":
    unittest.main()
