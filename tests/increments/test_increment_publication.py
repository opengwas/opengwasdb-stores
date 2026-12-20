"""Increment preparation binds the staged result without touching the release."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import shutil
import tempfile
import unittest

import yaml
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from ogstores import amendment, bundle, engine, increment, increment_plan, index, paths, plan, register, release, run
from ogstores.increment_publication import IncrementPublicationRefused, publish_increment
from ogstores.release import ReleaseInProgressError, ReleaseLocks
from test_cpra_source_record import DBSNP_PINS, FORM, SEQUENCE, SHA, TABLE
from test_increments import (
    STORE_ID, accept, carry_not_imputed, materialise_work, row, write_hybrid_bundle, write_increment,
)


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

    def declare_references(self, *, cpra: bool = False) -> None:
        recipe = yaml.safe_load((self.bundle_root / "build.yaml").read_text(encoding="utf-8"))
        recipe["build"]["options"]["variant-reference"] = "/data/variants.tsv"
        if cpra:
            for phase in ("build", "complete"):
                recipe[phase]["options"].update({"byte-genome": "/data/byte-genome", "dbsnp": "/data/dbsnp"})
        (self.bundle_root / "build.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")
        self.record_published_steps()

    def planned_steps(self) -> list:
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        fmt = str(self.parent_info["format_version"])
        return increment_plan.plan_increment(loaded, 1, self.root, source_format=fmt).steps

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
            STORE_ID, 1, artifact_root=self.root, registry_root=self.registry,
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
        process.join(10)
        if process.is_alive():
            process.kill()
            process.join()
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

    def configure_cpra(self) -> None:
        from ogstores.source_record import cpra_naming_identity

        provenance = {
            "reference_sequence": {**SEQUENCE, "sha256": "e" * 64},
            "dbsnp": {
                "build": "157", "reference": "GRCh38.p14", "table": TABLE,
                "vcf": {"sha256": "c" * 64}, "merged": {"sha256": "d" * 64},
            },
            "completion": {"ld_panel_digest": SHA},
        }
        self.declare_references(cpra=True)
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
        attestation = {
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


if __name__ == "__main__":
    unittest.main()
