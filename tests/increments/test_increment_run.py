"""The supervised runner uses the Increment's checked paths and keeps its evidence."""

from __future__ import annotations

import tempfile
import unittest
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
