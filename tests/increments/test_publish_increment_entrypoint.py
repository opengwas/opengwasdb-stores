"""The supported Increment workflow shares Stage preflight and recovers first."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest.mock import patch

from ogstores import amendment, bundle, engine, paths, register, release, run
from ogstores.publish_increment import main
from ogstores.increment_recovery import step_records_sha256
import test_increment_execution as stage_fixture
import test_increment_publication as publication_fixture
from test_increments import STORE_ID, edit_increment


class TestPublishIncrementEntrypoint(unittest.TestCase):
    def setUp(self) -> None:
        self.stage = stage_fixture.TestIncrementExecution()
        self.addCleanup(self.stage.doCleanups)
        self.stage.setUp()
        self.artifacts = self.stage.artifacts
        self.root_args = [
            "--artifact-root", str(self.artifacts), "--registry-root", str(self.stage.registry),
        ]
        self.marker = paths.publication_marker(STORE_ID, self.artifacts)
        self.private = paths.store_dir(STORE_ID, self.artifacts) / "increments/0001"

    def invoke(self, *args: str) -> tuple[int, str, str]:
        out, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors):
            result = main([STORE_ID, *self.root_args, *args])
        return result, out.getvalue(), errors.getvalue()

    def make_private_stores(self) -> None:
        for name in ("observed.opengwasdb", "completed.opengwasdb"):
            (self.private / name).mkdir(parents=True)
            (self.private / name / "manifest.json").write_text("{}")

    def test_dry_run_shares_plan_and_does_not_create_locks_or_private_outputs(self) -> None:
        root = self.artifacts.parent
        before = {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}
        result, out, errors = self.invoke("--dry-run")
        self.assertEqual(result, 0, errors)
        self.assertIn("Increment 0001", out)
        self.assertEqual(out.count("splice-release"), 2)
        self.assertIn("--plan", out)
        self.assertEqual(before, {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")})

    def test_dry_run_checks_pending_marker_before_disputed_inputs(self) -> None:
        self.marker.write_text("a marker waiting for recovery")
        with patch("ogstores.bundle.load", side_effect=AssertionError("disputed Bundle was read")), patch(
            "ogstores.register.load_publication_marker", side_effect=AssertionError("marker was opened"),
        ):
            result, _, errors = self.invoke("--dry-run")
        self.assertEqual(result, 1)
        self.assertIn("Rerun without --dry-run", errors)
        self.assertEqual(self.marker.read_text(), "a marker waiting for recovery")
        self.assertFalse(paths.release_lock_path(STORE_ID, self.artifacts).exists())

    def test_replay_holds_ordinary_lock_and_reports_matching_increment_without_bundle_lookup(self) -> None:
        self.make_private_stores()
        self.marker.write_text("pending")
        marker = {"increment": {"number": 1}}

        def replay(*args, **kwargs):
            self.assertIsNotNone(release.lock_holder(STORE_ID, self.artifacts))
            self.marker.unlink()
            return marker

        with patch("ogstores.bundle.load", side_effect=AssertionError("disputed Bundle was read")), patch(
            "ogstores.register.load_publication_marker", return_value=marker,
        ), patch("ogstores.register.complete_publication", side_effect=replay) as complete:
            result, out, errors = self.invoke("--increment", "1")
        self.assertEqual(result, 0, errors)
        self.assertIn("already published (recovered)", out)
        complete.assert_called_once_with(STORE_ID, self.artifacts, staged_registry=self.stage.registry)
        self.assertFalse(self.private.exists())

    def test_stage_runs_unlocked_and_hands_the_exact_splice_record_to_publication(self) -> None:
        self.make_private_stores()

        def publish(store_id, number, *, artifact_root, registry_root, accepted_content_sha256, expected_splice, expected_records):
            self.assertEqual(number, 1)
            self.assertIsNone(release.lock_holder(store_id, artifact_root))
            self.assertIsNotNone(release.lock_holder(store_id, paths.increment_locks_root(artifact_root)))
            record = paths.record_path(STORE_ID, "increment-0001-splice", self.artifacts)
            self.assertEqual(expected_splice, run.read_record(record))
            self.assertEqual(len(accepted_content_sha256), 64)
            self.assertEqual(expected_records, step_records_sha256(STORE_ID, 1, self.artifacts))
            return {}

        with patch("ogstores.increment_publication.publish_increment", side_effect=publish) as transaction:
            result, out, errors = self.invoke()
        self.assertEqual(result, 0, errors)
        self.assertIn("published OGS-", out)
        transaction.assert_called_once()
        self.assertFalse(self.private.exists())
        self.assertTrue(paths.record_path(STORE_ID, "increment-0001-splice", self.artifacts).exists())

    def test_completed_stage_retries_before_preparation_without_rebuilding(self) -> None:
        receipt = self.stage.stage()
        with patch("ogstores.publish_increment.stage_increment", side_effect=AssertionError("Stage reran")), patch(
            "ogstores.increment_publication.publish_increment", return_value={},
        ) as transaction:
            result, out, errors = self.invoke()
        self.assertEqual(result, 0, errors)
        self.assertIn("published OGS-", out)
        transaction.assert_called_once_with(
            STORE_ID, 1, artifact_root=self.artifacts, registry_root=self.stage.registry,
            accepted_content_sha256=receipt.accepted_content_sha256, expected_splice=receipt.records[-1].to_dict(),
            expected_records=step_records_sha256(STORE_ID, 1, self.artifacts),
        )

    def test_completed_stage_binds_every_step_record_digest(self) -> None:
        receipt = self.stage.stage()
        bound = run.read_record(paths.work_dir(STORE_ID, self.artifacts) / "increments/0001/stage.json")
        names = {f"increment-0001-{name}" for name in ("splice-plan", "splice")}  # a Drop plans no build
        self.assertEqual(set(bound["step_records_sha256"]), names)
        with patch("ogstores.publish_increment.stage_increment", side_effect=AssertionError("Stage reran")), patch(
            "ogstores.increment_publication.publish_increment", return_value={},
        ) as transaction:
            result, _, errors = self.invoke()
        self.assertEqual(result, 0, errors)  # unchanged records resume
        self.assertEqual(transaction.call_args.kwargs["expected_records"], bound["step_records_sha256"])
        plan_record = paths.record_path(STORE_ID, "increment-0001-splice-plan", self.artifacts)
        record = run.read_record(plan_record)
        # Argv and success metadata stay intact; only the payload is replaced.
        run.write_record_atomically({**record, "stdout": '{"replaced": true}\n'}, plan_record)
        with patch("ogstores.publish_increment.stage_increment", side_effect=AssertionError("Stage reran")), patch(
            "ogstores.increment_publication.publish_increment", return_value={},
        ) as transaction:
            result, _, errors = self.invoke()
        self.assertNotEqual(result, 0)
        self.assertIn("Step Record changed after the completed Stage", errors)
        transaction.assert_not_called()
        self.assertEqual(receipt.number, 1)

    def test_completed_stage_rechecks_the_active_format(self) -> None:
        self.stage.stage()
        with patch("ogstores.runtime.REQUIRED_FORMAT_VERSION", "0.4.0"), patch(
            "ogstores.increment_publication.publish_increment",
        ) as transaction:
            result, _, errors = self.invoke()
        self.assertEqual(result, 1)
        self.assertIn("does not match the active 0.4.0", errors)
        transaction.assert_not_called()

    def test_changed_candidate_cannot_reuse_completed_stage_receipt(self) -> None:
        receipt = self.stage.stage()
        manifest = receipt.candidate / "manifest.json"
        candidate = json.loads(manifest.read_text())
        candidate["fingerprint"]["sha256"] = "0" * 64
        manifest.write_text(json.dumps(candidate))
        with patch("ogstores.increment_publication.publish_increment") as transaction:
            result, _, errors = self.invoke()
        self.assertEqual(result, 1)
        self.assertIn("private splice Store changed", errors)
        transaction.assert_not_called()

    def test_already_published_cleanup_requires_the_current_register_lineage(self) -> None:
        self.make_private_stores()
        edit_increment(self.stage.change, status="published", published={"release_id": "candidate"})
        result, _, errors = self.invoke("--increment", "1")
        self.assertEqual(result, 1)
        self.assertIn("current register", errors)
        self.assertTrue(self.private.exists())
        run.write_record_atomically({
            "success": True, "increments": [{"increment": 1, "release_id": "candidate"}],
        }, self.stage.register_record)
        result, out, errors = self.invoke("--increment", "1")
        self.assertEqual(result, 0, errors)
        self.assertIn("already published", out)
        self.assertFalse(self.private.exists())


class TestPublishIncrementRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.publication = publication_fixture.TestIncrementPublication()
        self.addCleanup(self.publication.doCleanups)
        self.publication.setUp()
        self.enterContext(patch("ogstores.runtime.verify_runtime_for_commands", return_value=engine.EngineIdentity(
            "/fixture/opengwasdb", "f" * 40, "fixture",
        )))
        self.enterContext(patch(
            "ogstores.increment_execution._info",
            side_effect=lambda candidate, executable: self.publication.info([executable, "info", str(candidate)]),
        ))
        self.root = self.publication.root
        self.registry = self.publication.registry

    def invoke(self) -> tuple[int, str, str]:
        out, errors = io.StringIO(), io.StringIO()
        args = [STORE_ID, "--artifact-root", str(self.root), "--registry-root", str(self.registry)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors), patch(
            "ogstores.publish_increment.stage_increment", side_effect=AssertionError("Stage reran during recovery"),
        ):
            result = main(args)
        return result, out.getvalue(), errors.getvalue()

    def _replay_prepared(self, boundary: str) -> None:
        self.publication.crash(boundary)
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))
        result, out, errors = self.invoke()
        self.assertEqual(result, 0, errors)
        self.assertIn("published OGS-", out)
        self.assertFalse(self.publication.candidate.exists())

    def test_replays_work_only_prepared_payload_without_staging_again(self) -> None:
        self._replay_prepared("increment-work-prepared")

    def test_replays_complete_prepared_payload_without_staging_again(self) -> None:
        self._replay_prepared("publication-started")

    def test_prepared_payload_refuses_changed_splice_record_bytes(self) -> None:
        self.publication.crash("increment-work-prepared")
        step = self.publication.step
        step.write_bytes(step.read_bytes() + b"\n")
        result, _, errors = self.invoke()
        self.assertEqual(result, 1)
        self.assertIn("different splice Step Record", errors)
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))
        self.assertTrue(self.publication.candidate.exists())

    def test_default_retry_cleans_private_stores_after_marker_removal(self) -> None:
        private = paths.store_dir(STORE_ID, self.root) / "increments/0001"
        (private / "completed.opengwasdb").mkdir(parents=True)
        self.publication.crash("marker-removed")
        self.assertIsNone(register.load_publication_marker(STORE_ID, self.root))
        self.assertTrue(private.exists())
        result, out, errors = self.invoke()
        self.assertEqual(result, 0, errors)
        self.assertIn("already published", out)
        self.assertFalse(private.exists())
        self.assertTrue(self.publication.step.is_file())

    def test_workflow_settling_requires_both_committed_work_hashes_and_no_marker(self) -> None:
        self.publication.publish()
        b = bundle.load(STORE_ID, registry_root=self.registry)
        self.assertTrue(amendment.increment_work_current(b, self.root))
        marker = paths.publication_marker(STORE_ID, self.root)
        marker.touch()
        self.assertFalse(amendment.increment_work_current(b, self.root))
        marker.unlink()
        for p in (self.publication.manifest, self.publication.sidecar):
            original = p.read_bytes()
            p.write_bytes(original + b" ")
            self.assertFalse(amendment.increment_work_current(b, self.root))
            p.write_bytes(original)
        self.assertTrue(amendment.increment_work_current(b, self.root))


if __name__ == "__main__":
    unittest.main()
