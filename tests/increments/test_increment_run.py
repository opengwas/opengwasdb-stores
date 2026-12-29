"""The supervised runner uses the Increment's checked paths and keeps its evidence."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from ogstores import paths, run
from ogstores.plan import Step


class TestIncrementRun(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store_id = "OGS-00091"
        self.published = paths.store_path(self.store_id, self.root)
        self.published.mkdir(parents=True)
        (self.published / "manifest.json").write_text("original", encoding="utf-8")
        self.partial = paths.partial_store_path(self.store_id, self.root)
        self.step = Step(
            "increment-0001-splice",
            ["opengwasdb", "splice-release", str(self.published), str(self.partial), "--drop", "A2"],
            [self.published], [self.partial],
        )

    def test_canonical_source_cannot_be_used_as_increment_destination(self) -> None:
        step = Step(self.step.name, self.step.argv[:3] + [str(self.published)], [], [self.published])
        with self.assertRaisesRegex(ValueError, "Increment.*destination"):
            run.execute_step(step, self.store_id, artifact_root=self.root)
        self.assertEqual((self.published / "manifest.json").read_text(encoding="utf-8"), "original")

    def test_hard_linked_increment_record_refuses(self) -> None:
        from os import link

        record = paths.record_path(self.store_id, self.step.name, self.root)
        record.parent.mkdir()
        target = self.root / "serving-record"
        target.write_text("protected", encoding="utf-8")
        link(target, record)
        with self.assertRaisesRegex(ValueError, "hard links"):
            run.execute_step(self.step, self.store_id, artifact_root=self.root)
        self.assertEqual(target.read_text(encoding="utf-8"), "protected")

    def test_a_dense_increment_runs_its_layouts_commands_and_no_other(self) -> None:
        """An interrupted Dense build starts again: `build-dense-vcf` keeps no checkpoint to resume."""
        stores = paths.store_dir(self.store_id, self.root) / "increments" / "0001"
        work = paths.work_dir(self.store_id, self.root) / "increments" / "0001"
        observed, completed = stores / "observed.opengwasdb", stores / "completed.opengwasdb"
        build = Step("increment-0001-build", [
            "opengwasdb", "build-dense-vcf", str(work / "analyses.tsv"), str(observed), "--increment-of",
            str(self.published), "--admission-record", str(work / "admission"),
        ], [], [observed, work / "admission"])
        complete = Step("increment-0001-complete", [
            "opengwasdb", "complete-dense", str(observed), str(completed), "--increment-of", str(self.published),
            "--n-workers", "8"], [], [completed])
        for step, phase in ((build, "build"), (complete, "complete")):
            self.assertEqual(run._increment_output_paths(step, self.store_id, self.root, "0001", phase), step.outputs)
        with self.assertRaisesRegex(ValueError, "invalid Increment command"):
            run._increment_output_paths(replace(build, argv=["opengwasdb", "complete-dense", *build.argv[2:]]),
                                        self.store_id, self.root, "0001", "build")
        self.assertFalse(run.increment_resumes(build))
        with self.assertRaisesRegex(ValueError, "build-dense-vcf keeps no checkpoint to resume"):
            run.increment_resume_argv(build, observed)
        self.assertTrue(run.increment_resumes(complete))
        self.assertEqual(run.increment_resume_argv(complete, completed), [
            "opengwasdb", "complete-dense-resume", str(stores / ".completed.opengwasdb.checkpoint"), "--n-workers", "8"])


if __name__ == "__main__":  # the suite runs this file as a script
    unittest.main()
