"""The supported Increment workflow shares Stage preflight and recovers first."""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest.mock import patch

from ogstores import paths, release, run
from ogstores.publish_increment import main
import test_increment_execution as stage_fixture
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

        def publish(store_id, number, *, artifact_root, registry_root, accepted_content_sha256, expected_splice):
            self.assertEqual(number, 1)
            self.assertIsNone(release.lock_holder(store_id, artifact_root))
            record = paths.record_path(STORE_ID, "increment-0001-splice", self.artifacts)
            self.assertEqual(expected_splice, run.read_record(record))
            self.assertEqual(len(accepted_content_sha256), 64)
            return {}

        with patch("ogstores.increment_publication.publish_increment", side_effect=publish) as transaction:
            result, out, errors = self.invoke()
        self.assertEqual(result, 0, errors)
        self.assertIn("published OGS-", out)
        transaction.assert_called_once()
        self.assertFalse(self.private.exists())
        self.assertTrue(paths.record_path(STORE_ID, "increment-0001-splice", self.artifacts).exists())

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


if __name__ == "__main__":
    unittest.main()
