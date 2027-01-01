"""Increment preparation binds the staged result without touching the release."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import subprocess
import shutil
import sys
import tempfile
import unittest

import yaml
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from ogstores import amendment, bundle, engine, increment, increment_plan, index, paths, plan, register, release, run
from ogstores.increment_publication import IncrementPublicationRefused, publish_increment
from ogstores.publish_increment import main as publish_increment_main
from ogstores.release import ReleaseInProgressError, ReleaseLocks
from test_cpra_source_record import DBSNP_PINS, FORM, SEQUENCE, SHA, TABLE, dense_attestation
from test_increments import (
    CHANGE, ERRATUM, FAULT, STORE_ID, accept, carry_not_imputed, edit_increment, materialise_work, read_rows, row,
    write_hybrid_bundle, write_increment, write_mixed_increment,
)

#: How long a crash test waits for its publication to reach the boundary it dies at.
CRASH_TIMEOUT_SECONDS = 120


class TestIncrementPublication(unittest.TestCase):
    def setUp(self) -> None:
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        base = Path(scratch)
        self.root = base / "stage-artifacts"
        self.registry = base / "stage-checkout" / "stores"
        serving = base / "serving-artifacts"
        serving_registry = base / "serving-checkout" / "stores"
        serving.mkdir()
        serving_registry.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            paths.SERVING_ARTIFACT_ROOT_ENV: str(serving),
            paths.SERVING_REGISTRY_ROOT_ENV: str(serving_registry),
        }))
        self.bundle_root = write_hybrid_bundle(self.registry)
        materialise_work(self.bundle_root, self.root)
        self.number = 1
        self.change = write_increment(self.bundle_root, rows=[], drops=[
            {"analysis_id": "A2", "reason": "fixture", "defect": False},
        ])
        accept(self.change)
        self.digest = increment.content_sha256(self.change)
        self.parent = paths.store_path(STORE_ID, self.root)
        self.candidate = paths.partial_store_path(STORE_ID, self.root)
        self.register = paths.record_path(STORE_ID, "completion-register", self.root)
        build_register = paths.record_path(STORE_ID, "register", self.root)
        self.record_published_steps()
        index.write_bundle_summary(bundle.load(STORE_ID, registry_root=self.registry))
        run.write_record_atomically({
            "step": "register", "success": True, "inputs": [str(paths.record_path(STORE_ID, "build", self.root))],
        }, build_register)
        run.write_record_atomically({
            "step": "completion-register", "success": True,
            "inputs": [str(paths.record_path(STORE_ID, "complete", self.root))],
        }, self.register)
        self.parent.mkdir()
        self.candidate.mkdir()
        self.validation = self.bundle_root / "validation.yaml"
        self.manifest = paths.build_manifest_path(STORE_ID, self.root)
        self.sidecar = paths.build_manifest_sidecar_path(STORE_ID, self.root)
        self.fingerprint = {"algorithm": "opengwasdb-release-fingerprint-v1", "sha256": "9" * 64, "n_files": 1}
        self.parent_info = {
            "store_id": STORE_ID, "format_version": "0.3.1", "primary_layout": "hybrid",
            "completion_state": "reference_completed", "association_coverage": "gwas",
            "release_id": "parent", "n_analyses": 2, "fingerprint": self.fingerprint,
        }
        lineage = {
            "source_release_id": "parent", "source_fingerprint": self.fingerprint,
            "increment_release_id": None, "added": [], "dropped": ["A2"],
        }
        self.candidate_info = {
            **self.parent_info, "release_id": "candidate", "n_analyses": 1,
            "fingerprint": {**self.fingerprint, "sha256": "a" * 64}, "provenance": {"lineage": [lineage]},
        }
        for directory, info in ((self.parent, self.parent_info), (self.candidate, self.candidate_info)):
            (directory / "manifest.json").write_text(json.dumps(info), encoding="utf-8")
        self.report = {
            **lineage, "release_id": "candidate", "source": str(self.parent), "destination": str(self.candidate),
            "n_analyses_before": 2, "n_analyses_after": 1, "n_variants_before": 1, "n_variants_after": 1,
            "names": {"changed": []}, "post_steps": {"n_associations": 1, "n_top_hits": 0},
            "validate": {"ok": True, "errors": [], "warnings": []}, "phases": [],
        }
        self.step = paths.record_path(STORE_ID, "increment-0001-splice", self.root)
        self.step_record = {
            "step": self.step.stem, "store_id": STORE_ID, "record_path": str(self.step),
            "success": True, "exit_code": 0, "start_time": (datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
            "opengwasdb_executable": "/fixture/opengwasdb", "opengwasdb_rev": "f" * 40,
            "opengwasdb_version": "fixture", "elapsed_seconds": 1.25,
        }
        install = base / "direct_url.json"
        install.touch()
        self.write_step()
        self.enterContext(patch("ogstores.engine.executable_install_record", return_value=install))
        self.enterContext(patch("ogstores.engine.identify", return_value=engine.EngineIdentity(
            "/fixture/opengwasdb", "f" * 40, "fixture",
        )))
        self.enterContext(patch("ogstores.increment_publication.run_engine_json", side_effect=self.info))

    @staticmethod
    def info(argv: list[str]) -> dict:
        return json.loads((Path(argv[2]) / "manifest.json").read_text(encoding="utf-8"))

    def record_published_steps(self) -> None:
        """The published Store's own build and completion records, as `plan()` now composes them."""
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        for step in plan.plan(loaded, self.root):
            if step.name in {"build", "complete"}:
                run.write_record_atomically(
                    {"planned_argv": step.argv, "success": True}, paths.record_path(STORE_ID, step.name, self.root),
                )

    def declare_references(self, *, cpra: bool = False, variant_reference: bool = True) -> None:
        recipe = yaml.safe_load((self.bundle_root / "build.yaml").read_text(encoding="utf-8"))
        if variant_reference:
            recipe["build"]["options"]["variant-reference"] = "/data/variants.tsv"
        if cpra:
            for phase in ("build", "complete"):
                recipe[phase]["options"].update({"byte-genome": "/data/byte-genome", "dbsnp": "/data/dbsnp"})
        (self.bundle_root / "build.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
        self.record_published_steps()

    def planned_steps(self) -> list:
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        fmt = str(self.parent_info["format_version"])
        return increment_plan.plan_increment(loaded, self.number, self.root, source_format=fmt).steps

    def write_step(self) -> None:
        """Write the Step Records of the plan the Stage would have run, splice last."""
        self.step_record["stdout"] = json.dumps(self.report)
        for step in self.planned_steps():
            path = paths.record_path(STORE_ID, step.name, self.root)
            argv = ["/fixture/opengwasdb", *step.argv[1:]]
            record = {**self.step_record, "step": step.name, "record_path": str(path), "argv": argv}
            if path != self.step:
                record.pop("stdout")
            if step.argv[1] == "check-observed-view":
                record["stdout"] = json.dumps({"passed": True, "failures": []})
            run.write_record_atomically(record, path)

    def publish(self) -> dict:
        return publish_increment(
            STORE_ID, self.number, artifact_root=self.root, registry_root=self.registry,
            accepted_content_sha256=self.digest,
        )

    def test_publication_uses_the_ordinary_release_lock(self) -> None:
        lock = ReleaseLocks(self.root, staged=True)
        lock.acquire(STORE_ID)
        self.addCleanup(lock.release, STORE_ID)
        with self.assertRaises(ReleaseInProgressError):
            self.publish()

    def test_unaccepted_warning_leaves_live_bytes_unchanged(self) -> None:
        files = self.validation, self.register, self.manifest, self.sidecar
        before = {path: path.read_bytes() for path in files}
        self.report["validate"]["warnings"] = ["unexpected"]
        self.write_step()
        with self.assertRaisesRegex(IncrementPublicationRefused, "unaccepted.*unexpected"):
            self.publish()
        self.assertEqual({path: path.read_bytes() for path in files}, before)
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))

    def test_changed_accepted_digest_leaves_live_store_unchanged(self) -> None:
        self.digest = "e" * 64
        with self.assertRaisesRegex(IncrementPublicationRefused, "accepted Increment.*digest"):
            self.publish()
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")

    def test_a_release_id_an_archived_release_served_is_refused(self) -> None:
        """The staged release takes a release_id the Store never served, archived ones included (#627)."""
        archived = paths.replaced_dir(STORE_ID, "20261201T000000Z", self.root)
        archived.mkdir(parents=True)
        (archived / "validation.yaml").write_text(
            yaml.safe_dump({"status": "passed", "observed": {"release_id": "candidate"}}), encoding="utf-8")
        files = self.validation, self.register, self.manifest, self.sidecar
        before = {path: path.read_bytes() for path in files}
        with self.assertRaisesRegex(IncrementPublicationRefused, "as release candidate: .*already served"):
            self.publish()
        self.assertEqual({path: path.read_bytes() for path in files}, before)
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))

    def test_binds_parent_fingerprint(self) -> None:
        self.parent_info["fingerprint"] = {**self.fingerprint, "sha256": "b" * 64}
        (self.parent / "manifest.json").write_text(json.dumps(self.parent_info), encoding="utf-8")
        with self.assertRaisesRegex(IncrementPublicationRefused, "parent.*fingerprint"):
            self.publish()

    def test_publishes_folded_bundle_store_records_and_work(self) -> None:
        old_work = {p.name: p.read_bytes() for p in (self.manifest, self.sidecar)}
        marker = self.publish()
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "candidate")
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))
        self.assertIn("A2", self.bundle_root.joinpath("analyses.tsv").read_text(encoding="utf-8"))
        self.assertNotIn("A2", self.manifest.read_text(encoding="utf-8"))
        archive = Path(marker["archive"])
        for name, content in old_work.items():
            self.assertEqual((archive / "work" / name).read_bytes(), content)
        self.assertEqual(run.read_record(self.register)["increments"][0]["increment"], 1)
        self.assertEqual(run.read_record(self.register)["increments"][0]["source_release_id"], "parent")
        observed = yaml.safe_load(self.validation.read_text(encoding="utf-8"))["observed"]
        self.assertEqual(bundle.top_hit_counts_text(observed), '{"5e-8":0}')

    def test_publication_syncs_parent_entries_before_marker_and_archive_moves(self) -> None:
        stamp = "20261130T000000Z"
        archive = paths.replaced_dir(STORE_ID, stamp, self.root)
        backup = paths.backup_store_path(STORE_ID, self.root)
        marker = paths.publication_marker(STORE_ID, self.root)
        staged_root = self.registry / ".staging"
        staged_bundle = staged_root / f"{STORE_ID}.increment-0001"
        before_marker = []
        before_archive_move = []
        sync = run.fsync_dir

        def track_sync(directory: Path) -> None:
            if staged_root.is_dir() and not archive.exists() and not marker.exists():
                before_marker.append((directory, staged_bundle.is_dir()))
            if archive.is_dir() and backup.is_dir():
                before_archive_move.append(directory)
            sync(directory)

        with patch("ogstores.run.fsync_dir", side_effect=track_sync), patch(
            "ogstores.register.unused_archive_stamp", return_value=stamp,
        ):
            self.publish()

        registry_parent_sync = before_marker.index((self.registry, False))
        folded_bundle_sync = before_marker.index((staged_root, True))
        self.assertLess(registry_parent_sync, folded_bundle_sync)
        self.assertEqual(before_archive_move, [archive.parent, self.parent.parent])

    def crash(self, boundary: str) -> None:
        from multiprocessing import get_context

        def publish_until_fault() -> None:
            os.environ[run.KILL_AT_ENV] = boundary
            self.publish()

        process = get_context("fork").Process(target=publish_until_fault)
        process.start()
        # A loaded host (the full suite on 32 cores) can take more than 10 s to reach a boundary;
        # this test killed it then, and its -9 read as an outside kill (#647). Its own timeout says so.
        process.join(CRASH_TIMEOUT_SECONDS)
        if process.is_alive():
            process.kill()
            process.join()
            self.fail(f"the publication did not reach {boundary} within {CRASH_TIMEOUT_SECONDS} s; this test killed it")
        self.assertEqual(process.exitcode, 137, boundary)

    def recover(self) -> dict | None:
        lock = ReleaseLocks(self.root, staged=True)
        lock.acquire(STORE_ID)
        try:
            return register.complete_publication(STORE_ID, self.root, staged_registry=self.registry)
        finally:
            lock.release(STORE_ID)

    def test_a_replay_rechecks_what_serving_served_before_it_moves_anything(self) -> None:
        """Serving may have published the candidate's id since the marker was written (#627).

        Serving moves its predecessor into an archive before writing its
        Validation Record, so it is caught both ways: an archive without a
        record (history unknown) and one whose record names the id.
        """
        serving = Path(os.environ[paths.SERVING_ARTIFACT_ROOT_ENV])
        archived = paths.replaced_dir(STORE_ID, "20261219T000000Z", serving)
        for boundary in ("marker-written", "store-published"):
            with self.subTest(boundary=boundary):
                case = TestIncrementPublication()
                case.setUp()
                try:
                    serving = Path(os.environ[paths.SERVING_ARTIFACT_ROOT_ENV])
                    archived = paths.replaced_dir(STORE_ID, "20261219T000000Z", serving)
                    case.crash(boundary)
                    files = (case.validation, case.register, case.manifest, case.sidecar,
                             paths.publication_marker(STORE_ID, case.root))
                    before = {path: path.read_bytes() for path in files}
                    stores = sorted(str(p.relative_to(case.root)) for p in case.root.rglob("manifest.json"))
                    archived.mkdir(parents=True)
                    with self.assertRaisesRegex(register.PublicationError, "no readable validation.yaml.*marker is kept"):
                        case.recover()
                    (archived / "validation.yaml").write_text(
                        yaml.safe_dump({"status": "passed", "observed": {"release_id": "candidate"}}), encoding="utf-8")
                    with self.assertRaisesRegex(register.PublicationError,
                                                "as release candidate: .*already served.*marker is kept"):
                        case.recover()
                    self.assertEqual({path: path.read_bytes() for path in files}, before)
                    self.assertEqual(sorted(str(p.relative_to(case.root)) for p in case.root.rglob("manifest.json")),
                                     stores)
                    (archived / "validation.yaml").write_text(
                        yaml.safe_dump({"status": "passed", "observed": {"release_id": "elsewhere"}}), encoding="utf-8")
                    self.assertIsNotNone(case.recover())
                    self.assertEqual(case.info(["", "", str(case.parent)])["release_id"], "candidate")
                finally:
                    case.doCleanups()

    def test_crash_after_first_prepare_rename_reuses_only_verified_orphan(self) -> None:
        self.crash("increment-work-prepared")
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))
        self.assertIsNone(self.recover())
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")
        self.publish()
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "candidate")

    def test_changed_orphan_leaves_canonical_release_untouched(self) -> None:
        self.crash("increment-work-prepared")
        prepared = self.parent.parent / f".{STORE_ID}.increment-0001.publication"
        changed = prepared / "new" / self.manifest.name
        changed.write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(IncrementPublicationRefused, "recorded work-file publication states"):
            self.publish()
        self.assertTrue(changed.is_file())
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")

    def test_unrecognised_empty_directory_in_orphan_is_preserved(self) -> None:
        self.crash("increment-work-prepared")
        prepared = self.parent.parent / f".{STORE_ID}.increment-0001.publication"
        unknown = prepared / "new" / "unrecognised"
        unknown.mkdir()
        with self.assertRaisesRegex(IncrementPublicationRefused, "unexpected entries"):
            self.publish()
        self.assertTrue(unknown.is_dir())
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")

    def test_crash_before_marker_retries_verified_prepared_payload(self) -> None:
        self.crash("publication-started")
        self.assertIsNone(self.recover())
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")
        self.publish()
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "candidate")

    def ordinary_release(self, *arguments: str) -> tuple[int, str, str]:
        with patch("sys.stdout", new_callable=io.StringIO) as out, patch("sys.stderr", new_callable=io.StringIO) as err:
            result = release.main([
                STORE_ID, "--stage", "--config", f"artifact_root={self.root}", f"registry_root={self.registry}",
                *arguments,
            ])
        return result, out.getvalue(), err.getvalue()

    def test_ordinary_staged_force_respects_the_private_increment_lock(self) -> None:
        locks_root = paths.increment_locks_root(self.root)
        active = ReleaseLocks(locks_root, staged=True)
        active.acquire(STORE_ID)
        self.addCleanup(active.release_all)
        before = (self.candidate / "manifest.json").read_bytes()
        with patch("ogstores.release.subprocess.run", return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Nothing to be done.\n", stderr="",
        )) as snakemake:
            result, _, error = self.ordinary_release("--config", "force=1")
        self.assertEqual(result, 1, error)
        self.assertIn("private Increment lock", error)
        snakemake.assert_not_called()
        self.assertEqual((self.candidate / "manifest.json").read_bytes(), before)
        self.assertIsNone(release.lock_holder(STORE_ID, self.root))

    def test_ordinary_staged_release_replays_bundle_exchange_before_checking_amendments(self) -> None:
        self.crash("increment-bundle-exchanged")
        b = bundle.load(STORE_ID, registry_root=self.registry)
        self.assertTrue(amendment.bundle_changes(b, self.root))
        self.assertIn("A2", self.manifest.read_text(encoding="utf-8"))
        def check_locks(*args, **kwargs):
            self.assertIsNotNone(release.lock_holder(STORE_ID, self.root))
            self.assertIsNotNone(release.lock_holder(STORE_ID, paths.increment_locks_root(self.root)))

        with patch("ogstores.release._cleanup_metadata", side_effect=check_locks), patch(
            "ogstores.release.post_additions_of", return_value=[],
        ), patch("ogstores.release.subprocess.run", return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Nothing to be done.\n", stderr="",
        )):
            result, output, error = self.ordinary_release()
        self.assertEqual(result, 0, error)
        self.assertIn("completed the interrupted publication", output)
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))
        self.assertFalse(amendment.bundle_changes(bundle.load(STORE_ID, registry_root=self.registry), self.root))
        self.assertNotIn("A2", self.manifest.read_text(encoding="utf-8"))

    def test_corruption_of_live_bundle_refuses_before_restarting_store_swap(self) -> None:
        self.crash("marker-written")
        self.validation.write_text("changed outside transaction", encoding="utf-8")
        with self.assertRaisesRegex(IncrementPublicationRefused, "bundle files differ"):
            self.recover()
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")
        self.assertIsNotNone(register.load_publication_marker(STORE_ID, self.root))

    def test_corruption_of_live_work_leaves_post_exchange_marker_pending(self) -> None:
        self.crash("increment-bundle-exchanged")
        self.sidecar.write_text("changed outside transaction", encoding="utf-8")
        with self.assertRaisesRegex(IncrementPublicationRefused, "recorded work-file publication states"):
            self.recover()
        self.assertIsNotNone(register.load_publication_marker(STORE_ID, self.root))
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), "changed outside transaction")

    def test_a_file_the_gate_held_that_changed_during_staging_refuses_and_keeps_the_stage(self) -> None:
        """The reviewed exclusions are checked again under the publication lock, before the marker (#647 review 2).

        The gate pins the release configs and exclusion tables it judged; staging takes hours, so
        publication holds them again. A change refuses, names the file, and keeps the staged copy.
        """
        import hashlib

        table = self.root.parent / "reviewed-exclusions.tsv"
        table.write_text("analysis_id\tsource\treason\n", encoding="utf-8")
        pinned = {str(table): hashlib.sha256(table.read_bytes()).hexdigest()}
        table.write_text("analysis_id\tsource\treason\nA1\towner\tremove: withdrawn\n", encoding="utf-8")
        staged = paths.partial_store_path(STORE_ID, self.root)
        with self.assertRaisesRegex(IncrementPublicationRefused, f"changed during staging: {table}.*the staged Increment is kept"):
            publish_increment(STORE_ID, self.number, artifact_root=self.root, registry_root=self.registry,
                              accepted_content_sha256=self.digest, held=pinned)
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))
        self.assertTrue(staged.is_dir())
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")
        pinned[str(table)] = hashlib.sha256(table.read_bytes()).hexdigest()
        publish_increment(STORE_ID, self.number, artifact_root=self.root, registry_root=self.registry,
                          accepted_content_sha256=self.digest, held=pinned)
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "candidate")

    def test_no_exchange_support_leaves_no_marker_or_live_changes(self) -> None:
        with patch("ogstores.directory_exchange.exchange", return_value=False):
            with self.assertRaisesRegex(IncrementPublicationRefused, "does not support atomic"):
                self.publish()
        self.assertIsNone(self.recover())
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")

    def test_reopened_executable_must_match_step_record(self) -> None:
        with patch("ogstores.engine.identify", return_value=engine.EngineIdentity(
            "/fixture/opengwasdb", "0" * 40, "another-version",
        )):
            with self.assertRaisesRegex(IncrementPublicationRefused, "does not match its recorded install"):
                self.publish()

    def test_all_durable_post_marker_boundaries_recover(self) -> None:
        from ogstores.increment_publication import INCREMENT_PUBLICATION_BOUNDARIES

        for boundary in INCREMENT_PUBLICATION_BOUNDARIES[2:]:
            with self.subTest(boundary=boundary):
                case = TestIncrementPublication()
                case.setUp()
                try:
                    case.crash(boundary)
                    marker = case.recover()
                    if boundary == "marker-removed":
                        self.assertIsNone(marker)
                    else:
                        self.assertIsNotNone(marker)
                    self.assertEqual(case.info(["", "", str(case.parent)])["release_id"], "candidate")
                    self.assertIn("candidate", case.validation.read_text(encoding="utf-8"))
                    self.assertNotIn("A2", case.manifest.read_text(encoding="utf-8"))
                    self.assertIsNone(case.recover())
                finally:
                    case.doCleanups()

    def test_a_legacy_add_can_publish_to_collision_record_format(self) -> None:
        self.parent_info["format_version"] = "0.3.0"
        self.declare_references()
        shutil.rmtree(self.change)
        self.change = write_increment(
            self.bundle_root, rows=[row("N1")],
            drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}],
        )
        accept(self.change)
        self.digest = increment.content_sha256(self.change)
        lineage = self.candidate_info["provenance"]["lineage"][-1]
        lineage.update(added=["N1"], increment_release_id="private")
        self.candidate_info["n_analyses"] = 2
        self.report.update(added=["N1"], increment_release_id="private", n_analyses_after=2)
        for directory, info in ((self.parent, self.parent_info), (self.candidate, self.candidate_info)):
            (directory / "manifest.json").write_text(json.dumps(info), encoding="utf-8")
        self.write_step()
        self.publish()
        self.assertEqual(self.info(["", "", str(self.parent)])["format_version"], "0.3.1")

    def summary(self) -> dict:
        return yaml.safe_load((self.bundle_root / "summary.yaml").read_text(encoding="utf-8"))

    def test_drop_regenerates_summary_in_the_atomic_fold(self) -> None:
        before = self.summary()
        self.publish()
        after = self.summary()
        self.assertEqual(after, bundle.summarise(bundle.load(STORE_ID, registry_root=self.registry)))
        self.assertEqual(after["n_analyses"], before["n_analyses"] - 1)

    def carry(self, named: dict[str, str]) -> None:
        """The parent carries a bound not-imputed table (#618); its published records are the plan's with it."""
        carry_not_imputed(self.bundle_root, named)
        self.record_published_steps()
        index.write_bundle_summary(bundle.load(STORE_ID, registry_root=self.registry))
        self.write_step()

    def table(self) -> dict[str, str] | None:
        path = self.bundle_root / bundle.NOT_IMPUTED_SIDECAR
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def test_a_drop_of_a_named_analysis_rebinds_the_table_in_the_atomic_fold(self) -> None:
        self.carry({"A1": "counts studies (1)", "A2": "counts studies (2)"})
        old = (self.bundle_root / bundle.NOT_IMPUTED_SIDECAR).read_bytes()
        self.publish()
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        self.assertEqual(self.table(), {"A1": "counts studies (1)"})
        self.assertEqual(bundle.not_imputed_binding(loaded.build),
                         hashlib.sha256((self.bundle_root / bundle.NOT_IMPUTED_SIDECAR).read_bytes()).hexdigest())
        self.assertEqual(bundle.check(loaded, registry_root=self.registry), [])
        audit = [line.split("\t") for line in (self.bundle_root / "analyses.tsv").read_text().splitlines()]
        header = audit[0]
        dropped = next(dict(zip(header, r)) for r in audit[1:] if r[header.index("analysis_id")] == "A2")
        self.assertEqual(dropped["exclude_from_build"], "true")
        # The predecessor's table is bound in the publication's history, the bundle before the exchange.
        self.assertTrue(run.read_record(self.register)["increments"])
        self.assertNotEqual(old, (self.bundle_root / bundle.NOT_IMPUTED_SIDECAR).read_bytes())

    def test_the_last_named_drop_takes_the_table_and_binding_and_survives_recovery(self) -> None:
        for boundary in ("increment-work-prepared", "publication-started", "increment-bundle-exchanged"):
            with self.subTest(boundary=boundary):
                case = TestIncrementPublication()
                case.setUp()
                try:
                    case.carry({"A2": "counts studies"})
                    case.crash(boundary)
                    if case.recover() is None:
                        case.publish()
                    loaded = bundle.load(STORE_ID, registry_root=case.registry)
                    self.assertIsNone(case.table())
                    self.assertNotIn(bundle.NOT_IMPUTED_KEY, loaded.build)
                    self.assertEqual(bundle.check(loaded, registry_root=case.registry), [])
                    self.assertEqual(case.info(["", "", str(case.parent)])["release_id"], "candidate")
                finally:
                    case.doCleanups()

    def replace_and_readmit(self) -> None:
        """The increment adds N1, replaces A1 from a repaired source, re-admits X1 and drops A2 (#643)."""
        self.parent_info["format_version"] = "0.3.0"
        self.declare_references()
        shutil.rmtree(self.change)
        self.change = write_mixed_increment(self.bundle_root)
        accept(self.change)
        self.digest = increment.content_sha256(self.change)
        lineage = self.candidate_info["provenance"]["lineage"][-1]
        # The engine's own account (ADR 0112 §1): a replaced id is added and dropped, and named replaced.
        membership = {"added": ["N1", "A1", "X1"], "dropped": ["A2", "A1"], "replaced": ["A1"],
                      "increment_release_id": "private"}
        lineage.update(membership)
        self.candidate_info["n_analyses"] = 3
        self.report.update(membership, n_analyses_after=3)
        for directory, info in ((self.parent, self.parent_info), (self.candidate, self.candidate_info)):
            (directory / "manifest.json").write_text(json.dumps(info), encoding="utf-8")
        self.write_step()

    def assert_replaced_and_readmitted(self) -> None:
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        self.assertEqual(bundle.check(loaded, registry_root=self.registry), [])
        rows = read_rows(self.bundle_root / "analyses.tsv")
        self.assertEqual([r["analysis_id"] for r in rows], ["A2", "N1", "A1", "X1"])
        by_id = {r["analysis_id"]: r for r in rows}
        self.assertEqual(by_id["A1"]["source_file"], "/data/repaired/A1.tsv")
        self.assertEqual(by_id["X1"]["exclude_from_build"], "")
        kept = read_rows(self.change / "superseded" / "analyses.tsv")
        self.assertEqual([(r["analysis_id"], r["source_file"]) for r in kept],
                         [("A1", "/data/source/A1.tsv"), ("X1", "/data/source/X1.tsv")])
        self.assertEqual([line.split("\t")[1] for line in self.manifest.read_text().splitlines()[1:]],
                         ["N1", "A1", "X1"])
        entry = yaml.safe_load(self.validation.read_text(encoding="utf-8"))["increments"][-1]
        self.assertEqual(entry["replaced"], [{"analysis_id": "A1", **FAULT}])
        self.assertEqual(entry["readmitted"], [{"analysis_id": "X1", **CHANGE}])
        self.assertEqual([d["analysis_id"] for d in entry["dropped"]], ["A2"])
        self.assertEqual(entry["erratum"], {**ERRATUM, "replaced": ["A1"]})
        self.assertEqual(run.read_record(self.register)["increments"][-1]["replaced"], entry["replaced"])
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "candidate")

    def test_a_replacement_and_a_readmission_publish_beside_an_add_and_a_drop(self) -> None:
        self.replace_and_readmit()
        self.publish()
        self.assert_replaced_and_readmitted()

    def test_an_interrupted_replacement_recovers_at_every_bundle_boundary(self) -> None:
        for boundary in ("increment-work-prepared", "publication-started", "increment-bundle-exchanged",
                         "increment-work-1-written"):
            with self.subTest(boundary=boundary):
                case = TestIncrementPublication()
                case.setUp()
                try:
                    case.replace_and_readmit()
                    case.crash(boundary)
                    if case.recover() is None:
                        case.publish()
                    case.assert_replaced_and_readmitted()
                finally:
                    case.doCleanups()

    def test_add_regenerates_summary_in_the_atomic_fold(self) -> None:
        self.parent_info["format_version"] = "0.3.0"
        self.declare_references()
        shutil.rmtree(self.change)
        self.change = write_increment(
            self.bundle_root, rows=[row("N1"), row("N2", excluded="no_build_eligible_rows")],
            drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}],
        )
        accept(self.change)
        self.digest = increment.content_sha256(self.change)
        before = self.summary()
        lineage = self.candidate_info["provenance"]["lineage"][-1]
        lineage.update(added=["N1"], increment_release_id="private")
        self.candidate_info["n_analyses"] = 2
        self.report.update(added=["N1"], increment_release_id="private", n_analyses_after=2)
        for directory, info in ((self.parent, self.parent_info), (self.candidate, self.candidate_info)):
            (directory / "manifest.json").write_text(json.dumps(info), encoding="utf-8")
        self.write_step()
        self.publish()
        after = self.summary()
        self.assertEqual(after, bundle.summarise(bundle.load(STORE_ID, registry_root=self.registry)))
        self.assertEqual(
            (after["n_manifest"], after["n_admitted"], after["n_excluded"]),
            (before["n_manifest"] + 2, before["n_admitted"], before["n_excluded"] + 2),
        )

    def test_a_drop_with_only_excluded_candidates_publishes_from_its_splice_alone(self) -> None:
        # Planning and publication share one step selection (#560): an excluded
        # audit row is kept in the Bundle but plans no build, completion or check.
        shutil.rmtree(self.change)
        self.change = write_increment(
            self.bundle_root, rows=[row("X2", excluded="no_build_eligible_rows")],
            drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}],
        )
        accept(self.change)
        self.digest = increment.content_sha256(self.change)
        self.assertTrue(increment.get(
            bundle.load(STORE_ID, registry_root=self.registry), 1,
        ).adds_rows)
        self.publish()
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "candidate")
        steps = run.read_record(self.register)["increments"][0]["steps"]
        self.assertEqual([step["step"] for step in steps], ["increment-0001-splice"])

    def use_add_fixture(self) -> None:
        """An Add of N1 with a Drop of A2: every planned step has its Step Record."""
        shutil.rmtree(self.change)
        self.declare_references()
        self.change = write_increment(self.bundle_root, rows=[row("N1")], drops=[
            {"analysis_id": "A2", "reason": "fixture", "defect": False},
        ])
        accept(self.change)
        self.digest = increment.content_sha256(self.change)
        lineage = self.candidate_info["provenance"]["lineage"][-1]
        lineage.update(added=["N1"], increment_release_id="private")
        self.candidate_info["n_analyses"] = 2
        self.report.update(added=["N1"], increment_release_id="private", n_analyses_after=2)
        (self.candidate / "manifest.json").write_text(json.dumps(self.candidate_info), encoding="utf-8")
        self.write_step()

    def tamper(self, name: str, **fields: object) -> Path:
        path = paths.record_path(STORE_ID, f"increment-0001-{name}", self.root)
        record = run.read_record(path)
        run.write_record_atomically({**record, **fields}, path)
        return path

    def assert_refused_untouched(self, pattern: str) -> None:
        files = self.validation, self.register, self.manifest, self.sidecar
        before = {path: path.read_bytes() for path in files}
        with self.assertRaisesRegex(IncrementPublicationRefused, pattern):
            self.publish()
        self.assertEqual({path: path.read_bytes() for path in files}, before)
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")

    def test_a_splice_record_beyond_the_checked_fields_must_match_the_plan(self) -> None:
        # A valid Stage, then a record that still names this parent, destination
        # and engine but runs a different membership change.
        record = run.read_record(self.step)
        self.tamper("splice", argv=[*record["argv"], "--drop", "A1"])
        self.assert_refused_untouched("differs from its plan")

    def test_a_malformed_step_record_argv_is_a_controlled_refusal(self) -> None:
        self.use_add_fixture()
        for name in ("build", "splice"):
            good = run.read_record(paths.record_path(STORE_ID, f"increment-0001-{name}", self.root))["argv"]
            for bad in (7, "build-hybrid", [*good[:2], 7], None, {"argv": 1}):
                with self.subTest(name=name, argv=bad):
                    self.tamper(name, argv=bad)
                    self.assert_refused_untouched("argv|engine execution")
                    self.tamper(name, argv=good)

    def test_every_planned_step_record_must_match_the_plan(self) -> None:
        self.use_add_fixture()
        for name in ("build", "complete", "observed-view-check"):
            with self.subTest(name):
                good = run.read_record(paths.record_path(STORE_ID, f"increment-0001-{name}", self.root))
                self.tamper(name, argv=[*good["argv"], "--overwrite"])
                self.assert_refused_untouched("differs from its plan")
                self.tamper(name, argv=good["argv"])
        self.tamper("build", opengwasdb_rev="e" * 40)
        self.assert_refused_untouched("splice engine")

    def test_a_kept_build_is_published_under_both_engines(self) -> None:
        self.use_add_fixture()
        built = self.tamper("build", opengwasdb_rev="e" * 40)
        receipt = self.root / "kept.json"
        receipt.write_text(json.dumps({"schema": "ogstores-reviewed-kept-steps-v1", "reviews": [{
            "store_id": STORE_ID, "increment": 1, "accepted_content_sha256": self.digest,
            "records": {"build": hashlib.sha256(built.read_bytes()).hexdigest()},
            "kept_commit": "e" * 40, "splice_commit": "f" * 40, "reviewed": "fixture", "evidence": ["fixture"],
            "confirmed": {"by": "owner", "at": "2027-01-01",
                          "where": "https://github.com/opengwas/opengwasdb-stores/issues/647"},
        }]}))
        with patch("ogstores.kept_steps.RECEIPT", receipt):
            self.crash("increment-work-prepared")  # the retry checks the kept build again
            self.publish()
        engines = yaml.safe_load(self.validation.read_text())["build_environment"]["engines"]
        ran = {step: each["opengwasdb_commit"] for each in engines for step in each["steps"]}
        self.assertEqual(ran["increment-0001-build"], "e" * 40)
        self.assertEqual({ran[f"increment-0001-{name}"] for name in ("complete", "observed-view-check", "splice")},
                         {"f" * 40})

    def test_an_unreadable_receipt_of_kept_steps_refuses_publication(self) -> None:
        self.use_add_fixture()
        receipt = self.root / "kept.json"
        receipt.write_text("{")
        self.tamper("build", opengwasdb_rev="e" * 40)
        with patch("ogstores.kept_steps.RECEIPT", receipt):
            self.assert_refused_untouched("receipt of kept steps")

    def test_a_canonical_increment_parent_cannot_be_replaced_by_its_partial_alias(self) -> None:
        # The generic argv normaliser rewrites `.partial` in every executed token, so it
        # would accept this record as the planned published parent (#560 spec re-review).
        shutil.rmtree(self.change)
        self.change = write_increment(self.bundle_root, rows=[row("N1")], drops=[
            {"analysis_id": "A2", "reason": "fixture", "defect": False},
        ])
        lineage = self.candidate_info["provenance"]["lineage"][-1]
        lineage.update(added=["N1"], increment_release_id="private")
        self.candidate_info["n_analyses"] = 2
        self.report.update(added=["N1"], increment_release_id="private", n_analyses_after=2)
        self.configure_cpra()
        good = run.read_record(paths.record_path(STORE_ID, "increment-0001-complete", self.root))
        aliased = list(good["argv"])
        index = aliased.index("--increment-of") + 1
        self.assertEqual(aliased[index], str(self.parent))
        aliased[index] = f"{self.parent}.partial"
        self.tamper("complete", argv=aliased)
        self.assert_refused_untouched("differs from its plan")

    def test_a_replaced_observed_view_verdict_with_intact_metadata_is_refused(self) -> None:
        self.use_add_fixture()
        self.tamper("observed-view-check", stdout='{"passed": false, "failures": ["replaced"]}\n')
        self.assert_refused_untouched("Observed-View Check")

    def test_prepared_payload_binds_every_step_record_digest(self) -> None:
        self.use_add_fixture()
        self.crash("increment-work-prepared")
        with self.subTest("unchanged records resume"):
            marker = run.read_record(next(self.root.rglob("prepared.json")))
            self.assertEqual(set(marker["increment"]["step_records_sha256"]), {
                f"increment-0001-{name}" for name in ("build", "complete", "observed-view-check", "splice")
            })
        self.tamper("build", stderr="evidence replaced after the Stage; argv and success intact")
        with self.assertRaisesRegex(IncrementPublicationRefused, "differs from the staged evidence"):
            self.publish()
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))

    def test_an_accepted_exact_warning_can_publish(self) -> None:
        from test_increments import edit_increment

        warning = "accepted splice warning"
        edit_increment(self.change, accepted_warnings=[{
            "message": warning, "accepted_by": "Owner", "accepted_at": "2026-11-30T12:00:00Z",
        }])
        self.report["validate"]["warnings"] = [warning]
        self.write_step()
        self.publish()
        observed = yaml.safe_load(self.validation.read_text(encoding="utf-8"))
        self.assertEqual(observed["warnings"], [warning])

    def test_unchanged_bytes_on_a_newer_parent_register_refuse(self) -> None:
        timestamp = (datetime.now(UTC) + timedelta(minutes=1)).timestamp()
        os.utime(self.register, (timestamp, timestamp))
        with self.assertRaisesRegex(IncrementPublicationRefused, "published parent.*changed after"):
            self.publish()

    def configure_cpra(self, attestation: dict | None = None) -> None:
        from ogstores.source_record import cpra_naming_identity

        provenance = {
            "reference_sequence": {**SEQUENCE, "sha256": "e" * 64},
            "dbsnp": {
                "build": "157", "reference": "GRCh38.p14", "table": TABLE,
                "vcf": {"sha256": "c" * 64}, "merged": {"sha256": "d" * 64},
            },
            "completion": {"ld_panel_digest": SHA},
        }
        if attestation is None:
            self.declare_references(cpra=True)
        else:
            self.declare_references(cpra=True, variant_reference=False)
        lineage = self.candidate_info["provenance"]["lineage"]
        lineage[-1]["cpra_reference_inputs"] = {"byte_genome": "e" * 64, **DBSNP_PINS}
        self.parent_info.update(format_version="0.4.0", cpra_normal_form=FORM, provenance=provenance)
        self.candidate_info.update(format_version="0.4.0", cpra_normal_form=FORM, provenance={
            **provenance, "lineage": lineage,
        })
        for directory, info in ((self.parent, self.parent_info), (self.candidate, self.candidate_info)):
            (directory / "manifest.json").write_text(json.dumps(info), encoding="utf-8")
        val = yaml.safe_load(self.validation.read_text(encoding="utf-8"))
        val["observed"] = {"release_id": "parent", "format_version": "0.4.0"}
        self.validation.write_text(yaml.safe_dump(val), encoding="utf-8")
        attestation = attestation or {
            "format_version": "0.4.0", "store_id": STORE_ID, "release_id": "parent",
            "source_fingerprint": self.fingerprint, "cpra_normal_form": FORM,
            "dbsnp": cpra_naming_identity(provenance), "source_assembly": "GRCh38",
            "variant_reference_sha256": SHA, "reference_panel_sha256": None,
            "dbsnp_inputs": DBSNP_PINS, "ld_panel_digest": SHA, "indexed_subsets": {},
        }
        attestation.update(attested_by="Owner", evidence={key: "frozen fixture" for key in attestation})
        (self.change / increment.SOURCE_RECORD_FILE).write_text(json.dumps(attestation), encoding="utf-8")
        accept(self.change)
        self.digest = increment.content_sha256(self.change)
        self.write_step()

    def test_cpra_release_uses_the_exact_accepted_input_pins(self) -> None:
        self.configure_cpra()
        self.publish()
        self.assertEqual(self.info(["", "", str(self.parent)])["format_version"], "0.4.0")
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "candidate")

    def test_changed_cpra_consumed_bytes_refuse_publication(self) -> None:
        self.configure_cpra()
        self.candidate_info["provenance"]["lineage"][-1]["cpra_reference_inputs"]["dbsnp/provenance.json"] = "a" * 63 + "b"
        (self.candidate / "manifest.json").write_text(json.dumps(self.candidate_info), encoding="utf-8")
        with self.assertRaisesRegex(IncrementPublicationRefused, "differs from the accepted reference inputs"):
            self.publish()
        self.assertIsNone(self.recover())
        self.assertEqual(self.info(["", "", str(self.parent)])["release_id"], "parent")

    #: What a Dense splice of N1 and N2 says each lost for having no row on the Store's axis.
    AXIS_ROWS = [{"analysis_id": "N1", "rows_read": 1000, "off_axis": 25},
                 {"analysis_id": "N2", "rows_read": 3000, "off_axis": 3}]

    def use_dense_fixture(self) -> None:
        """A Dense Store with an accepted Increment that adds N1 and N2 and drops A2, staged."""
        recipe_p = self.bundle_root / "build.yaml"
        recipe = yaml.safe_load(recipe_p.read_text(encoding="utf-8"))
        recipe["layout"] = "dense"
        recipe["build"]["command"], recipe["complete"]["command"] = "build-dense-vcf", "complete-dense"
        recipe_p.write_text(yaml.safe_dump(recipe), encoding="utf-8")
        shutil.rmtree(self.change)
        self.change = write_increment(self.bundle_root, rows=[row("N1"), row("N2")], drops=[
            {"analysis_id": "A2", "reason": "fixture", "defect": False}])
        admission = paths.admission_record_path(STORE_ID, self.root)
        admission.mkdir()
        (admission / "admission.json").write_text("{}", encoding="utf-8")
        added = {"added": ["N1", "N2"], "increment_release_id": "private", "increment_rows": self.AXIS_ROWS}
        self.candidate_info["provenance"]["lineage"][-1].update(added)
        for info in (self.parent_info, self.candidate_info):
            info["primary_layout"] = "dense"
        self.candidate_info["n_analyses"] = 3
        self.report.update(added, n_analyses_after=3, eaf_baselines_filled=7)
        self.report["post_steps"].update(n_rows_without_observation=12, n_empty_rows=5)
        self.configure_cpra(attestation=dense_attestation(fingerprint=self.fingerprint))

    def test_a_dense_publication_says_what_each_added_analysis_lost_to_the_fixed_axis(self) -> None:
        """opengwasdb ADR 0125 §2: a variant with no row on the Store's axis is dropped, and never silently."""
        self.use_dense_fixture()
        self.publish()
        entry = run.read_record(self.register)["increments"][0]
        self.assertEqual(entry["increment_rows"], self.AXIS_ROWS)
        self.assertEqual((entry["eaf_baselines_filled"], entry["n_rows_without_observation"], entry["n_empty_rows"]),
                         (7, 12, 5))
        for said in ("28 of 4,000 source rows (0.70%)", "N1 lost the largest share, 25 of 1,000 (2.50%)"):
            self.assertIn(said, entry["release_note"])
        recorded = yaml.safe_load(self.validation.read_text(encoding="utf-8"))["increments"][0]
        published = yaml.safe_load((self.change / increment.INCREMENT_FILE).read_text(encoding="utf-8"))["published"]
        for block in (recorded, published):
            self.assertEqual((block["increment_rows"], block["release_note"]), (self.AXIS_ROWS, entry["release_note"]))

    def test_a_dense_splice_that_does_not_count_an_added_analysis_is_refused(self) -> None:
        self.use_dense_fixture()
        first, second = self.AXIS_ROWS
        for name, lineage, report in (
            ("none counted", None, None), ("one uncounted", [first], [first]),
            ("more lost than read", [{**first, "off_axis": 1001}, second], [{**first, "off_axis": 1001}, second]),
            ("the report disagrees", self.AXIS_ROWS, [{**first, "off_axis": 0}, second]),
        ):
            with self.subTest(name):
                self.candidate_info["provenance"]["lineage"][-1]["increment_rows"] = lineage
                self.report["increment_rows"] = report
                (self.candidate / "manifest.json").write_text(json.dumps(self.candidate_info), encoding="utf-8")
                self.write_step()
                self.assert_refused_untouched("increment_rows")

    def test_the_parent_and_the_staged_release_have_the_bundles_layout(self) -> None:
        self.use_dense_fixture()
        for path, info in ((self.parent, self.parent_info), (self.candidate, self.candidate_info)):
            with self.subTest(path.name):
                stamp = (path / "manifest.json").stat()
                (path / "manifest.json").write_text(json.dumps({**info, "primary_layout": "hybrid"}), encoding="utf-8")
                with self.assertRaisesRegex(IncrementPublicationRefused, "must be completed dense releases"):
                    self.publish()
                (path / "manifest.json").write_text(json.dumps(info), encoding="utf-8")
                os.utime(path / "manifest.json", (stamp.st_atime, stamp.st_mtime))


class TestSuccessiveIncrementsAfterANamedDrop(unittest.TestCase):
    """A drop that takes a not-imputed name is carried by the published lineage (ADR 0045 §§1, 5, 7; #618).

    The original completion record still names the generated table; the
    publication that changed the declaration records how, and the next
    ordinary Increment is compared to the original through that evidence.
    Every sequence runs through `publish_increment` on the synthetic fixture.
    """

    NAMED = {"A1": "counts studies (1)", "A2": "counts studies (2)"}

    def setUp(self) -> None:
        self.case = TestIncrementPublication()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        # A later publication also reads the archived Stores' ids (#627), as the fixture's info does.
        self.case.enterContext(patch("ogstores.store_info.run_engine_json",
                                     side_effect=lambda argv, runner=None: self.case.info(argv)))
        self.case.declare_references()

    def stage(self, number: int, *, rows: list[dict[str, str]] = (), drops: tuple[str, ...] = ()) -> None:
        """Stage accepted Increment `number` on the release the last publication left, as the route would."""
        case = self.case
        parent = case.info(["", "", str(case.parent)])
        case.parent_info = parent
        case.number = number
        case.change = write_increment(case.bundle_root, number, rows=list(rows), drops=[
            {"analysis_id": a, "reason": "fixture", "defect": False} for a in drops])
        accept(case.change)
        case.digest = increment.content_sha256(case.change)
        added = [r["analysis_id"] for r in rows if not r["exclude_from_build"]]
        after = parent["n_analyses"] + len(added) - len(drops)
        lineage = {
            "source_release_id": parent["release_id"], "source_fingerprint": parent["fingerprint"],
            "increment_release_id": f"private-{number}" if added else None, "added": added, "dropped": list(drops),
        }
        case.candidate_info = {
            **parent, "release_id": f"candidate-{number}", "n_analyses": after,
            "fingerprint": {**case.fingerprint, "sha256": hashlib.sha256(f"{number}".encode()).hexdigest()},
            "provenance": {"lineage": [lineage]},
        }
        case.candidate.mkdir(exist_ok=True)
        (case.candidate / "manifest.json").write_text(json.dumps(case.candidate_info), encoding="utf-8")
        case.report = {
            **case.report, **lineage, "release_id": f"candidate-{number}",
            "n_analyses_before": parent["n_analyses"], "n_analyses_after": after,
        }
        case.step = paths.record_path(STORE_ID, f"increment-{increment.directory_name(number)}-splice", case.root)
        case.step_record["start_time"] = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
        case.write_step()

    def plan(self, number: int) -> list:
        loaded = bundle.load(STORE_ID, registry_root=self.case.registry)
        return increment_plan.plan_increment(loaded, number, self.case.root, source_format="0.3.1").steps

    def walk(self) -> list[str]:
        """What the ordinary unforced release's guard says of the bundle now (ADR 0037 walk)."""
        return amendment.bundle_changes(bundle.load(STORE_ID, registry_root=self.case.registry), self.case.root)

    def binding(self) -> str | None:
        return bundle.not_imputed_binding(bundle.load(STORE_ID, registry_root=self.case.registry).build)

    def evidence(self, number: int) -> tuple[object, object, object]:
        """The publication's not-imputed evidence in the declaration, the register and the Validation Record."""
        case = self.case
        name = increment.directory_name(number)
        declared = yaml.safe_load((case.bundle_root / "increments" / name / increment.INCREMENT_FILE).read_text(
            encoding="utf-8"))["published"].get("not_imputed")
        entries = {e["increment"]: e for e in run.read_record(case.register)["increments"]}
        validation = {e["increment"]: e for e in yaml.safe_load(case.validation.read_text(encoding="utf-8"))["increments"]}
        return declared, entries[number].get("not_imputed"), validation[number].get("not_imputed")

    def last_drop(self) -> str:
        """The parent names only A2; accepted Increment 1 drops it and publishes. The original binding."""
        self.case.carry({"A2": self.NAMED["A2"]})
        original = self.binding()
        self.case.publish()
        return original

    def refusals(self) -> tuple[list[str], str]:
        """What the ordinary release's guard, and planning accepted Increment 2 (adding N1), say now."""
        case = self.case
        directory = case.bundle_root / "increments" / "0002"
        if not directory.exists():
            accept(write_increment(case.bundle_root, 2, rows=[row("N1")]))
        with self.assertRaises(ValueError) as refused:
            self.plan(2)
        return self.walk(), str(refused.exception)

    def assert_refused(self, fragment: str) -> None:
        walk, planned = self.refusals()
        self.assertTrue(any(fragment in change for change in walk), walk)
        self.assertIn(fragment, planned)

    def edit_register(self, change) -> None:
        record = run.read_record(self.case.register)
        change(record)
        run.write_record_atomically(record, self.case.register)

    def relocate_recorded_table(self, path: str) -> None:
        """The original completion record names another table than the staged generated one."""
        producer = paths.record_path(STORE_ID, "complete", self.case.root)
        record = run.read_record(producer)
        argv = record["planned_argv"]
        argv[argv.index("--not-imputed") + 1] = path
        run.write_record_atomically(record, producer)

    def edit_published(self, number: int, change) -> None:
        directory = self.case.bundle_root / "increments" / increment.directory_name(number)
        document = yaml.safe_load((directory / increment.INCREMENT_FILE).read_text(encoding="utf-8"))
        change(document["published"])
        edit_increment(directory, published=document["published"])

    def test_the_next_disjoint_increment_plans_after_the_last_named_drop(self) -> None:
        case = self.case
        case.carry({"A2": self.NAMED["A2"]})
        original = self.binding()
        producer = paths.record_path(STORE_ID, "complete", case.root)
        recorded = producer.read_bytes()
        self.assertIn("--not-imputed", run.read_record(producer)["planned_argv"])
        case.publish()
        self.assertIsNone(case.table())
        self.assertIsNone(self.binding())
        expected = {"sha256_before": original, "removed": ["A2"], "sha256_after": None}
        self.assertEqual(self.evidence(1), (expected, expected, expected))
        self.stage(2, rows=[row("N1")])
        self.assertEqual([s.name for s in self.plan(2)][-1], "increment-0002-splice")
        self.assertEqual(self.walk(), [])
        self.assertEqual(producer.read_bytes(), recorded)

    def test_the_first_observed_only_addition_does_not_block_later_releases(self) -> None:
        """An Increment that adds the first named sparse Analysis binds the table; the lineage proves it (#643).

        The original completion record names no ``--not-imputed``. The ordinary release's guard
        and the next Increment's plan accept the addition the publication recorded, and only it:
        the table placed elsewhere, or its lineage unrecorded, is still refused.
        """
        case = self.case
        producer = paths.record_path(STORE_ID, "complete", case.root)
        self.assertNotIn("--not-imputed", run.read_record(producer)["planned_argv"])
        shutil.rmtree(case.change)
        self.stage(1, rows=[row("N1")])
        (case.change / "sidecars").mkdir(exist_ok=True)
        (case.change / "sidecars" / increment.NOT_IMPUTED_NAME).write_bytes(
            bundle.render_not_imputed({"N1": "sparse targeted array"}))
        accept(case.change)
        case.digest = increment.content_sha256(case.change)
        case.write_step()
        case.publish()
        bound = self.binding()
        expected = {"sha256_before": None, "removed": [], "sha256_after": bound, "added": ["N1"]}
        self.assertEqual(self.evidence(1), (expected, expected, expected))
        self.assertEqual(self.walk(), [])
        self.stage(2, rows=[row("N2")])
        self.assertEqual([s.name for s in self.plan(2)][-1], "increment-0002-splice")
        # Only the addition the lineage records: without it, the flag is a recipe change again.
        self.edit_register(lambda record: record["increments"][0].pop("not_imputed"))
        self.edit_published(1, lambda published: published.pop("not_imputed"))
        self.assertTrue(any("became `--not-imputed" in change for change in self.walk()), self.walk())

    def test_partial_drops_and_unrelated_increments_carry_the_lineage_to_later_ones(self) -> None:
        case = self.case
        case.carry(self.NAMED)
        original = self.binding()
        shutil.rmtree(case.change)
        self.stage(1, drops=("A1",))
        case.publish()
        partial = self.binding()
        self.assertEqual(partial, hashlib.sha256(bundle.render_not_imputed({"A2": self.NAMED["A2"]})).hexdigest())
        self.assertEqual(self.evidence(1)[1], {"sha256_before": original, "removed": ["A1"], "sha256_after": partial})
        self.stage(2, rows=[row("N1")])
        case.publish()
        self.assertEqual(self.evidence(2), (None, None, None))
        self.stage(3, drops=("A2",))
        case.publish()
        self.assertEqual(self.evidence(3)[1], {"sha256_before": partial, "removed": ["A2"], "sha256_after": None})
        self.stage(4, rows=[row("N2")])
        case.publish()
        self.assertEqual(self.walk(), [])
        self.stage(5, rows=[row("N3")])
        self.assertEqual(self.walk(), [])
        # The chain must be continuous: a change that does not start where the last one left is refused.
        broken = {"sha256_before": original, "removed": ["A2"], "sha256_after": None}
        self.edit_published(3, lambda block: block.update(not_imputed=broken))
        self.edit_register(lambda record: record["increments"][2].update(not_imputed=broken))
        self.assert_refused("increment 0003 changed the not-imputed declaration from")

    def test_a_restored_or_rebound_table_under_the_same_filename_is_refused(self) -> None:
        self.last_drop()
        carry_not_imputed(self.case.bundle_root, {"A1": self.NAMED["A1"]})
        self.assert_refused("but increment 0001's publication left no table")

    def test_a_partial_drop_then_an_unexplained_removal_or_rebinding_is_refused(self) -> None:
        case = self.case
        case.carry(self.NAMED)
        shutil.rmtree(case.change)
        self.stage(1, drops=("A1",))
        case.publish()
        self.assertEqual(self.walk(), [])
        carry_not_imputed(case.bundle_root, {"A2": "another reason"})
        self.assert_refused("increment 0001's publication left")
        (case.bundle_root / bundle.NOT_IMPUTED_SIDECAR).unlink()
        recipe = yaml.safe_load((case.bundle_root / "build.yaml").read_text(encoding="utf-8"))
        del recipe[bundle.NOT_IMPUTED_KEY]
        (case.bundle_root / "build.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
        self.assert_refused("became `nothing`")

    def test_an_explicit_table_at_the_staged_path_after_the_removal_is_refused(self) -> None:
        self.last_drop()
        recipe = yaml.safe_load((self.case.bundle_root / "build.yaml").read_text(encoding="utf-8"))
        recipe["complete"]["options"]["not-imputed"] = str(paths.not_imputed_path(STORE_ID, self.case.root))
        (self.case.bundle_root / "build.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
        self.assert_refused("removed the generated sidecars/not_imputed.json")

    def test_another_recipe_change_beside_the_removal_is_compared_whole(self) -> None:
        self.last_drop()
        recipe = yaml.safe_load((self.case.bundle_root / "build.yaml").read_text(encoding="utf-8"))
        recipe["complete"]["options"]["ancestry"] = "AFR"
        (self.case.bundle_root / "build.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
        self.assert_refused("--not-imputed")

    def test_missing_failed_or_unrelated_evidence_is_refused(self) -> None:
        cases = {
            "register entry lacks it": (
                lambda t: t.edit_register(lambda r: r["increments"][0].pop("not_imputed")),
                "in its declaration but None in the register record"),
            "both lack it": (
                lambda t: (t.edit_register(lambda r: r["increments"][0].pop("not_imputed")),
                           t.edit_published(1, lambda b: b.pop("not_imputed"))),
                "became `nothing`"),
            "it names an Analysis the increment does not drop": (
                lambda t: (t.edit_register(lambda r: r["increments"][0]["not_imputed"].update(removed=["A1"])),
                           t.edit_published(1, lambda b: b["not_imputed"].update(removed=["A1"]))),
                "names A1, which the increment does not drop"),
            "it leaves a table": (
                lambda t: (t.edit_register(lambda r: r["increments"][0]["not_imputed"].update(sha256_after="0" * 64)),
                           t.edit_published(1, lambda b: b["not_imputed"].update(sha256_after="0" * 64))),
                "publication left " + "0" * 64),
            "the publishing register did not succeed": (
                lambda t: t.edit_register(lambda r: r.update(success=False)), "became `nothing`"),
            "the original record names a table elsewhere": (
                lambda t: t.relocate_recorded_table("/data/elsewhere/not_imputed.json"),
                "`--not-imputed /data/elsewhere/not_imputed.json` became `nothing`"),
        }
        for label, (tamper, fragment) in cases.items():
            with self.subTest(label):
                other = TestSuccessiveIncrementsAfterANamedDrop()
                other.setUp()
                try:
                    other.last_drop()
                    tamper(other)
                    walk, planned = other.refusals()
                    self.assertTrue(any(fragment in change for change in walk), walk)
                    self.assertIn(fragment, planned)
                finally:
                    other.doCleanups()

    def test_an_unrelated_drop_explains_no_removed_declaration(self) -> None:
        case = self.case
        case.carry({"A1": self.NAMED["A1"]})
        case.publish()  # Increment 1 drops A2, which the table does not name
        self.assertEqual(self.evidence(1), (None, None, None))
        (case.bundle_root / bundle.NOT_IMPUTED_SIDECAR).unlink()
        recipe = yaml.safe_load((case.bundle_root / "build.yaml").read_text(encoding="utf-8"))
        del recipe[bundle.NOT_IMPUTED_KEY]
        (case.bundle_root / "build.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
        self.assert_refused("became `nothing`")

    def test_removing_an_explicit_table_at_the_staged_path_is_refused(self) -> None:
        case = self.case
        recipe_p = case.bundle_root / "build.yaml"
        recipe = yaml.safe_load(recipe_p.read_text(encoding="utf-8"))
        recipe["complete"]["options"]["not-imputed"] = str(paths.not_imputed_path(STORE_ID, case.root))
        recipe_p.write_text(yaml.safe_dump(recipe), encoding="utf-8")
        case.record_published_steps()
        index.write_bundle_summary(bundle.load(STORE_ID, registry_root=case.registry))
        case.write_step()
        case.publish()
        self.assertEqual(self.walk(), [])
        del recipe["complete"]["options"]["not-imputed"]
        recipe_p.write_text(yaml.safe_dump(recipe), encoding="utf-8")
        self.assert_refused("became `nothing`")

    def test_the_original_completion_s_own_evidence_must_name_the_replaced_declaration(self) -> None:
        case = self.case
        case.carry({"A2": self.NAMED["A2"]})
        producer = paths.record_path(STORE_ID, "complete", case.root)
        table = str(paths.not_imputed_path(STORE_ID, case.root))
        for read, fragment in ((self.binding(), None), ("f" * 64, "replaced")):
            with self.subTest(read=read):
                record = run.read_record(producer)
                record["evidence"] = {"inputs": [{"path": table, "digest": {"sha256": read}}]}
                run.write_record_atomically(record, producer)
                if not case.register.read_text().count('"increments"'):
                    case.publish()
                if fragment is None:
                    self.assertEqual(self.walk(), [])
                else:
                    self.assert_refused(fragment)

    def read_by_producer(self, digest: str | None) -> None:
        """The original completion's evidence names the staged table with `digest`, as a gated completion's does."""
        producer = paths.record_path(STORE_ID, "complete", self.case.root)
        record = run.read_record(producer)
        table = str(paths.not_imputed_path(STORE_ID, self.case.root))
        record["evidence"] = {"inputs": [{"path": table, "digest": {"sha256": digest}}]}
        run.write_record_atomically(record, producer)

    def test_a_declaration_regenerated_at_the_same_path_is_refused_before_the_first_drop(self) -> None:
        """The producer read A1 and A2; a regenerated table names only A2 at the same path (#618 review)."""
        case = self.case
        case.carry(self.NAMED)
        self.read_by_producer(self.binding())
        self.assertEqual(self.walk(), [])
        carry_not_imputed(case.bundle_root, {"A2": self.NAMED["A2"]})
        regenerated = self.binding()
        files = case.validation, case.register, case.manifest, case.sidecar, case.bundle_root / "build.yaml"
        before = {path: path.read_bytes() for path in files}
        with self.assertRaisesRegex(IncrementPublicationRefused, f"but build.yaml binds {regenerated}"):
            case.publish()
        self.assertEqual({path: path.read_bytes() for path in files}, before)
        self.assertIsNone(register.load_publication_marker(STORE_ID, case.root))
        self.assertEqual(case.info(["", "", str(case.parent)])["release_id"], "parent")
        with self.assertRaisesRegex(ValueError, f"but build.yaml binds {regenerated}"):
            self.plan(1)
        self.assertTrue(any(f"but build.yaml binds {regenerated}" in c for c in self.walk()), self.walk())

    def test_the_producer_s_own_table_and_an_explicit_file_still_compare(self) -> None:
        case = self.case
        case.carry(self.NAMED)
        self.read_by_producer(self.binding())
        case.publish()  # drops A2: a partial change from the producer's own declaration
        self.assertEqual(self.walk(), [])
        other = TestSuccessiveIncrementsAfterANamedDrop()
        other.setUp()
        try:  # a recipe's own file at the staged path is an ordinary input, held by the sequence evidence
            recipe_p = other.case.bundle_root / "build.yaml"
            recipe = yaml.safe_load(recipe_p.read_text(encoding="utf-8"))
            recipe["complete"]["options"]["not-imputed"] = str(paths.not_imputed_path(STORE_ID, other.case.root))
            recipe_p.write_text(yaml.safe_dump(recipe), encoding="utf-8")
            other.case.record_published_steps()
            other.read_by_producer("e" * 64)
            self.assertEqual(other.walk(), [])
        finally:
            other.doCleanups()

    def test_a_forced_replacement_ends_the_lineage(self) -> None:
        case = self.case
        self.last_drop()
        self.edit_register(lambda record: record.pop("increments"))
        self.assert_refused("became `nothing`")
        case.record_published_steps()  # what the forced rebuild's own completion records
        self.assertEqual(self.walk(), [])

    def test_the_evidence_survives_recovery_at_every_bundle_boundary(self) -> None:
        for boundary in ("increment-work-prepared", "publication-started", "increment-bundle-exchanged"):
            with self.subTest(boundary=boundary):
                other = TestSuccessiveIncrementsAfterANamedDrop()
                other.setUp()
                try:
                    other.case.carry({"A2": self.NAMED["A2"]})
                    original = other.binding()
                    other.case.crash(boundary)
                    if other.case.recover() is None:
                        other.case.publish()
                    expected = {"sha256_before": original, "removed": ["A2"], "sha256_after": None}
                    self.assertEqual(other.evidence(1), (expected, expected, expected))
                    other.stage(2, rows=[row("N1")])
                    self.assertEqual(other.walk(), [])
                finally:
                    other.doCleanups()


#: The `step` rule's body as every release before #618 recorded it (1bf0f44a). Snakemake records a rule's
#: code and reschedules its jobs when it changes, so the release's own Snakefile must still carry it.
HISTORICAL_STEP_RUN = """\
    run:
        step = next(
            s for s in get_steps(wildcards.store_id, wildcards.root)
            if s.name == wildcards.step
        )
        # A staged Column Map is up to date as far as Snakemake can tell, even
        # if it changed since: its bytes are checked here, before the step reads them.
        check_staged_column_map(wildcards.store_id, wildcards.root, step.inputs)
        run.run_step(
            step,
            store_id=wildcards.store_id,
            artifact_root=wildcards.root,
            resume=(step.name == "complete"),
            # The build phase's own pending publication is this run's to finish (#627).
            release_run=config.get("release_run"),
        )
"""


def historical_snakefile(destination: Path) -> Path:
    """The release's Snakefile with the `step` body releases before #618 recorded, and no onstart guards.

    Written from the current Snakefile, so only the rule body under test is
    historical. Its onstart guards are left out, as history is recorded with
    `--touch` before publication.
    """
    text = release.SNAKEFILE.read_text(encoding="utf-8")
    head, rule, rest = text.partition("\nrule step:\n")
    body_start = rest.index("    run:\n")
    body_end = rest.index("\n\n\nrule register:")
    destination.write_text(
        head + rule + rest[:body_start] + HISTORICAL_STEP_RUN.rstrip("\n") + rest[body_end:]
        + "\n\nonstart:\n    pass\n", encoding="utf-8")
    return destination


class TestTheWorkflowSettlesAfterTheLastNamedDrop(unittest.TestCase):
    """The ordinary unforced workflow stays settled across the route's last named drop (ADR 0045 §6; #618).

    The carried declaration is a checked part of its Release Bundle, not a
    Snakemake input: the input set Snakemake records for the completion is the
    same whether the bundle declares a table or not, so removing the last name
    changes nothing Snakemake compares, and the completion's history is left as
    it was. The history is real and as old as it can be: the release's own
    Snakefile, with the `step` body releases recorded before #618, records it
    (`--touch`, before publication), and every dry run uses the current
    Snakefile and Snakemake's default rerun triggers.
    """

    CHILD = "OGS-00092"

    def setUp(self) -> None:
        self.lineage = TestSuccessiveIncrementsAfterANamedDrop()
        self.lineage.setUp()
        self.addCleanup(self.lineage.doCleanups)
        self.case = self.lineage.case
        self.producer = paths.record_path(STORE_ID, "complete", self.case.root)
        self.checkout = release.snakemake_directory(self.invocation())

    def invocation(self) -> release.Invocation:
        return release.Invocation(stage=True, config={
            "registry_root": str(self.case.registry), "artifact_root": str(self.case.root)})

    def snakemake(self, *extra: str, snakefile: Path = release.SNAKEFILE,
                  targets: tuple[str, ...] = (STORE_ID,)) -> subprocess.CompletedProcess[str]:
        case = self.case
        return subprocess.run(
            [sys.executable, "-m", "snakemake", "--snakefile", str(snakefile), "--cores", "1",
             "--directory", str(self.checkout), *extra,
             "--config", f"registry_root={case.registry}", f"artifact_root={case.root}", "--", *targets],
            cwd=self.checkout, env=release.snakemake_env(case.root), capture_output=True, text=True, timeout=300,
        )

    def profile(self, name: str, settings: str) -> dict[str, str]:
        """A private Snakemake profile, selected as an inherited shell selects one: `SNAKEMAKE_PROFILE`."""
        directory = self.case.root.parent / f"{name}-profile"
        directory.mkdir(exist_ok=True)
        (directory / "config.yaml").write_text(settings, encoding="utf-8")
        return {"SNAKEMAKE_PROFILE": str(directory)}

    def explicit(self, store_id: str = STORE_ID) -> Path:
        """The recipe's own `complete.options.not-imputed`, at the path the carried table would be staged."""
        return paths.not_imputed_path(store_id, self.case.root)

    def use_explicit_file(self, recipe_p: Path, store_id: str) -> None:
        self.explicit(store_id).parent.mkdir(parents=True, exist_ok=True)
        self.explicit(store_id).write_bytes(bundle.render_not_imputed({"A2": "the recipe's own file"}))
        recipe = yaml.safe_load(recipe_p.read_text(encoding="utf-8"))
        recipe["complete"]["options"]["not-imputed"] = str(self.explicit(store_id))
        recipe_p.write_text(yaml.safe_dump(recipe), encoding="utf-8")

    def two_id_child(self) -> None:
        """A two-id child completing the release's Store, with an explicit file of its own."""
        case = self.case
        child = case.registry / self.CHILD
        child.mkdir()
        shutil.copy2(case.bundle_root / "analyses.tsv", child / "analyses.tsv")
        release_doc = yaml.safe_load((case.bundle_root / "release.yaml").read_text(encoding="utf-8"))
        release_doc.update(store_id=self.CHILD, derived_from=STORE_ID)
        (child / "release.yaml").write_text(yaml.safe_dump(release_doc), encoding="utf-8")
        recipe = yaml.safe_load((case.bundle_root / "build.yaml").read_text(encoding="utf-8"))
        recipe.pop("build")
        recipe["store_id"] = self.CHILD
        (child / "build.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
        self.use_explicit_file(child / "build.yaml", self.CHILD)

    def history(self, named: dict[str, str] | None = None, *, explicit: bool = False, child: bool = False) -> None:
        """The published release carries `named`; Snakemake recorded every planned step's job as it was built.

        With `explicit`, the recipe names a file of its own at the staged path
        instead (`complete.options`); with `child`, a two-id child completing
        the release's Store is recorded too.
        """
        case = self.case
        if named is not None:
            case.carry(named)
        if explicit:
            self.use_explicit_file(case.bundle_root / "build.yaml", STORE_ID)
            case.record_published_steps()
            index.write_bundle_summary(bundle.load(STORE_ID, registry_root=case.registry))
        if child:
            self.two_id_child()
        self.targets = (STORE_ID, self.CHILD) if child else (STORE_ID,)
        self.write_records(*self.targets)
        aside = case.parent.with_name("built-before-publication")
        case.parent.rename(aside)
        try:
            touched = self.snakemake("--touch", "--forceall", targets=self.targets,
                                     snakefile=historical_snakefile(case.root.parent / "history.smk"))
        finally:
            aside.rename(case.parent)
        self.assertEqual(touched.returncode, 0, touched.stdout[-2000:] + touched.stderr[-2000:])
        case.step_record["start_time"] = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
        case.write_step()
        self.producer_bytes = self.producer.read_bytes()
        self.assertEqual(self.jobs(), [])
        self.recorded = self.metadata()
        self.assertTrue(self.recorded)

    def write_records(self, *store_ids: str) -> None:
        """A successful record for every planned step that has none, as the build left them."""
        for store_id in store_ids:
            loaded = bundle.load(store_id, registry_root=self.case.registry)
            steps = [(step.name, step.argv) for step in plan.plan(loaded, self.case.root)]
            for name, argv in [*steps, (plan.release_register(loaded), [])]:
                record_p = paths.record_path(store_id, name, self.case.root)
                if not record_p.exists():
                    run.write_record_atomically({"planned_argv": argv, "success": True}, record_p)

    def metadata(self, *, besides: Path | None = None) -> dict[str, bytes]:
        """Every file of the history the profile in force selects, in the staged checkout: files or the database.

        `besides` leaves out the file-backend entry of that output.
        """
        directory = self.checkout / ".snakemake"
        selected = "metadata.db" if "persistence-backend: db" in self.profile_text() else "metadata"
        left_out = effective_metadata(self.invocation(), besides) if besides is not None else None
        return {
            str(path.relative_to(directory)): path.read_bytes() for path in sorted(directory.rglob("*"))
            if path.is_file() and path.relative_to(directory).parts[0] == selected and path != left_out
        }

    @staticmethod
    def profile_text() -> str:
        profile = os.environ.get("SNAKEMAKE_PROFILE")
        return (Path(profile) / "config.yaml").read_text(encoding="utf-8") if profile else ""

    def dry_run(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return self.snakemake("--dry-run", *extra, targets=getattr(self, "targets", (STORE_ID,)))

    def scheduled(self, *extra: str) -> list[tuple[str, str]]:
        """The (release, step) of every job a default-trigger dry run of the ordinary release schedules."""
        dry = self.dry_run(*extra)
        self.assertEqual(dry.returncode, 0, dry.stdout[-2000:] + dry.stderr[-2000:])
        output = dry.stdout + dry.stderr
        found = sorted((store_id, step or "") for _root, store_id, step in release.scheduled_jobs(output))
        if not found and "Nothing to be done" not in output:
            self.fail(output[-2000:])
        return found

    def jobs(self, *extra: str) -> list[str]:
        """The steps a default-trigger dry run schedules for the release itself."""
        return [step for store_id, step in self.scheduled(*extra) if store_id == STORE_ID]

    def assert_settled(self, *, besides: Path | None = None) -> None:
        """No job, and neither the producer's receipt nor Snakemake's history of it was rewritten.

        `besides`: an ordinary release's recovery clears the publication
        register's own entry, as it clears every publication's (#195).
        """
        self.assertEqual(self.scheduled(), [])
        self.assertEqual(self.producer.read_bytes(), self.producer_bytes)
        recorded = self.recorded if besides is None else {
            key: value for key, value in self.recorded.items()
            if self.checkout / ".snakemake" / key != effective_metadata(self.invocation(), besides)}
        self.assertEqual(self.metadata(besides=besides), recorded)
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.case.root))
        self.assertEqual(self.lineage.walk(), [])

    def test_the_route_s_last_named_drop_leaves_the_ordinary_workflow_settled(self) -> None:
        self.history({"A2": "counts studies (2)"})
        self.case.publish()
        self.assertIsNone(self.case.table())
        self.assert_settled()
        # Genuine drift still schedules: what the completion was made from changed since,
        # and a forced run schedules it whatever its history.
        self.assertIn("complete", self.jobs("--forceall"))
        self.assertIn("complete", self.jobs("--forcerun", str(self.producer)))
        self.rewrite(paths.record_path(STORE_ID, "register", self.case.root))
        self.assertIn("complete", self.jobs())

    def test_a_carried_declaration_is_checked_when_the_scheduler_plans_it(self) -> None:
        """Not a Snakemake input, the table is held to its binding as the DAG is built, dry runs included.

        Every planned step has its record, as a published release does, so a
        refusal only for the completion's own job would be set aside by
        Snakemake. The `step` rule's pre-run check stages it from the bound
        bytes again (`check_staged_column_map`; tests/workflow).
        """
        self.case.carry({"A1": "counts studies (1)", "A2": "counts studies (2)"})
        self.write_records(STORE_ID)
        carried = self.case.bundle_root / bundle.NOT_IMPUTED_SIDECAR
        for tampered, refusal in (("edited", "not the table build.yaml binds"), ("removed", "does not carry")):
            with self.subTest(table=tampered):
                if tampered == "edited":
                    carried.write_bytes(bundle.render_not_imputed({"A1": "edited after generation"}))
                else:
                    carried.unlink()
                dry = self.dry_run()
                self.assertNotEqual(dry.returncode, 0)
                self.assertIn(refusal, dry.stdout + dry.stderr)

    def test_an_explicit_file_is_a_scheduling_input_of_either_completion(self) -> None:
        """A recipe's own `--not-imputed` file: its own-Store completion's and a two-id child's (#618).

        Changed content with a newer mtime schedules that completion and its
        tail, and no other release. A deleted file is treated as Snakemake
        treats any deleted input of a recorded job, a reference pin's included:
        it schedules nothing by itself, and a run that schedules the
        completion is refused naming it.
        """
        self.history(explicit=True, child=True)
        self.case.publish()
        self.assert_settled()
        self.assertEqual(self.explicit().read_bytes(), bundle.render_not_imputed({"A2": "the recipe's own file"}))
        for store_id in (STORE_ID, self.CHILD):
            with self.subTest(completion=store_id):
                explicit = self.explicit(store_id)
                kept = explicit.read_bytes()
                stat = explicit.stat()
                explicit.write_bytes(bundle.render_not_imputed({"A1": "another decision"}))
                later = paths.record_path(store_id, "complete", self.case.root).stat().st_mtime + 60
                os.utime(explicit, (later, later))
                scheduled = self.scheduled()
                self.assertIn((store_id, "complete"), scheduled)
                self.assertEqual({job for job, _ in scheduled}, {store_id})
                explicit.unlink()
                self.assertEqual(self.scheduled(), [])
                dry = self.dry_run("--forcerun", str(paths.record_path(store_id, "complete", self.case.root)))
                self.assertNotEqual(dry.returncode, 0)
                self.assertIn("Missing input files", dry.stdout + dry.stderr)
                self.assertIn(str(explicit), dry.stdout + dry.stderr)
                explicit.write_bytes(kept)
                os.utime(explicit, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertEqual(self.scheduled(), [])

    def publish_increment_main(self) -> None:
        """`publish-increment`'s recovery of the pending publication, as an operator restarts it."""
        case = self.case
        with patch("ogstores.runtime.verify_runtime_for_commands", return_value=engine.EngineIdentity(
            "/fixture/opengwasdb", "f" * 40, "fixture",
        )), patch("ogstores.publish_increment.stage_increment", side_effect=AssertionError("Stage reran")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
            code = publish_increment_main([
                STORE_ID, "--artifact-root", str(case.root), "--registry-root", str(case.registry)])
        self.assertEqual(code, 0, errors.getvalue())

    def test_an_interrupted_drop_recovered_by_the_release_and_a_later_increment_stay_settled(self) -> None:
        """The ordinary release finishes the interrupted publication as it finishes every one (#195).

        That clears the publication register's own Snakemake entry, and only
        it: the completion's history and receipt are kept, and nothing is
        scheduled. A later ordinary Increment then publishes and schedules
        nothing either.
        """
        self.history({"A2": "counts studies (2)"})
        self.case.crash("increment-bundle-exchanged")
        self.assertIsNotNone(register.load_publication_marker(STORE_ID, self.case.root))
        self.assertTrue(release.finish_publication(self.invocation(), STORE_ID, self.case.root))
        self.assertIsNone(self.case.table())
        self.assert_settled(besides=self.case.register)
        self.lineage.stage(2, rows=[row("N1")])
        self.case.publish()
        self.assert_settled(besides=self.case.register)

    def test_a_profile_change_around_the_last_named_drop_schedules_nothing(self) -> None:
        """Recorded under one backend, dropped and run under the other, retried under the first (#618).

        The route writes no history, so neither backend's record of the
        completion is cleared, moved or rewritten, and Snakemake compares the
        same input set under either.
        """
        backends = {"file": "persistence-backend: file\n", "SQLite": "persistence-backend: db\n"}
        for recorded, other in (("file", "SQLite"), ("SQLite", "file")):
            with self.subTest(recorded=recorded, dropped_under=other):
                fresh = TestTheWorkflowSettlesAfterTheLastNamedDrop()
                fresh.setUp()
                try:
                    original = fresh.profile(recorded, backends[recorded])
                    with patch.dict(os.environ, original):
                        fresh.history({"A2": "counts studies (2)"})
                    with patch.dict(os.environ, fresh.profile(other, backends[other])):
                        self.assertEqual(fresh.jobs(), [])
                        fresh.case.crash("register-record-written")
                        self.assertEqual(fresh.dry_run().returncode, 0)
                        fresh.publish_increment_main()
                        self.assertEqual(fresh.jobs(), [])
                    with patch.dict(os.environ, original):
                        fresh.assert_settled()
                finally:
                    fresh.doCleanups()

    def test_a_staged_run_keeps_its_history_in_the_staged_checkout_whatever_profile_it_inherits(self) -> None:
        """An inherited profile's working directory or database URL never moves a staged run's history (#618).

        The staged dry run and the staged cleanup of Snakemake's metadata name
        the staged checkout, and the database the backend would choose there,
        on Snakemake's command line, which a profile cannot override. A run
        that is not staged is given neither.
        """
        self.write_records(STORE_ID)
        redirects = {
            "directory": "directory: {sibling}\n",
            "database URL": "persistence-backend: db\npersistence-backend-db-url: sqlite:///{sibling}/metadata.db\n",
        }
        for name, settings in redirects.items():
            sibling = self.case.root.parent / f"sibling-checkout-{name.replace(' ', '-')}"
            sibling.mkdir()
            with self.subTest(redirect=name), \
                    patch.dict(os.environ, self.profile(name.replace(" ", "-"), settings.format(sibling=sibling))):
                with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                    code = release.main([
                        STORE_ID, "--stage", "--dry-run", "--config",
                        f"artifact_root={self.case.root}", f"registry_root={self.case.registry}"])
                self.assertEqual(code, 0, out.getvalue()[-2000:] + err.getvalue()[-2000:])
                self.assertIn("Building DAG of jobs", out.getvalue() + err.getvalue())
                release._cleanup_metadata(self.invocation(), [self.case.register], root=self.case.root)
                self.assertEqual(list(sibling.iterdir()), [])
        self.assertNotIn("--directory", release.snakemake_argv(release.Invocation(targets=[STORE_ID]), dry_run=True))
        self.assertEqual(release.staged_history_options(release.Invocation(targets=[STORE_ID])), [])

    def rewrite(self, path: Path) -> None:
        """`path` holds other bytes, written after the completion's record."""
        record = run.read_record(path)
        record["rewritten"] = True
        run.write_record_atomically(record, path)
        later = self.producer.stat().st_mtime + 60
        os.utime(path, (later, later))


def effective_metadata(inv: release.Invocation, output: Path, subject: str = "metadata") -> Path:
    """Where Snakemake's file backend keeps what it recorded of the job that wrote `output`.

    Its urlsafe-base64 path, in chunks a file name can hold, under the staged
    checkout's `.snakemake/<subject>/` (`snakemake/persistence/file.py`).
    """
    snakemake = release.snakemake_directory(inv) / ".snakemake"
    encoded = base64.urlsafe_b64encode(str(output).encode()).decode()
    limit = os.pathconf(snakemake if snakemake.is_dir() else snakemake.parent, "PC_NAME_MAX") - 1
    chunks = [encoded[i:i + limit] for i in range(0, len(encoded), limit)]
    return (snakemake / subject).joinpath(*(["@" + chunk for chunk in chunks[:-1]] + chunks[-1:]))

if __name__ == "__main__":
    unittest.main()
