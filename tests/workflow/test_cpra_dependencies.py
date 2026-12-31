#!/usr/bin/env python3
"""The CPRA workflow uses external reference inputs alongside predecessor records."""

from __future__ import annotations

import tempfile
import unittest
from itertools import pairwise
from pathlib import Path

import yaml

from ogstores import paths
from test_workflow import create_dense_fixture_store, run_snakemake


class TestCPRAReferenceDependencies(unittest.TestCase):
    SAME_ID = "OGS-00051"
    CHILD = "OGS-00052"

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.registry = root / "stores"
        self.registry.mkdir()
        self.artifacts = root / "artifacts"
        self.artifacts.mkdir()
        self.genome = root / "genome.bytes"
        self.genome.touch()
        self.dbsnp = root / "dbsnp"
        self.dbsnp.mkdir()
        self.ld = [root / name for name in ("ld-eur", "ld-eur-y", "ld-eur-mt")]
        for store in self.ld:
            store.mkdir()

        for store_id in (self.SAME_ID, self.CHILD):
            directory = create_dense_fixture_store(
                self.registry, store_id, artifact_root=self.artifacts
            )
            recipe_path = directory / "build.yaml"
            recipe = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
            recipe.pop("artifacts", None)
            pins = {"byte-genome": str(self.genome), "dbsnp": str(self.dbsnp)}
            recipe["completion_state"] = "reference_completed"
            recipe["complete"] = {
                "command": "complete-dense",
                "options": {**pins, "ld-panel": str(root / "panel"), "ancestry": "EUR"},
            }
            recipe["post"] = {
                "top_hits": False,
                "rho": False,
                "clumps": True,
                "overview": False,
                "validate": True,
                "ld_stores": {"EUR": str(self.ld[0])},
                "ld_stores_y": {"EUR": str(self.ld[1])},
                "ld_stores_mt": {"EUR": str(self.ld[2])},
            }
            if store_id == self.SAME_ID:
                recipe["build"]["options"].update(pins)
            else:
                del recipe["build"]
                release_path = directory / "release.yaml"
                release = yaml.safe_load(release_path.read_text(encoding="utf-8"))
                release["derived_from"] = self.SAME_ID
                release_path.write_text(yaml.safe_dump(release), encoding="utf-8")
            recipe_path.write_text(yaml.safe_dump(recipe), encoding="utf-8")

    def record(self, store_id: str, step: str) -> Path:
        return paths.record_path(store_id, step, root=self.artifacts)

    def assert_rule_inputs(self, log: str, output: Path, expected: list[Path]) -> None:
        for input_line, output_line in pairwise(log.splitlines()):
            if output_line.strip() == f"output: {output}":
                self.assertEqual(input_line.strip(), "input: " + ", ".join(map(str, expected)))
                return
        self.fail(f"Dry run did not schedule {output}:\n{log}")

    def test_both_completion_routes_and_post_steps_keep_their_record_and_reference_edges(self) -> None:
        dry_run = run_snakemake(
            [self.SAME_ID, self.CHILD],
            registry_root=self.registry, artifact_root=self.artifacts, dry_run=True,
        )
        self.assertEqual(dry_run.returncode, 0, dry_run.stdout + dry_run.stderr)
        refs = [self.genome, self.dbsnp]
        for store_id, step, inputs in (
            (self.SAME_ID, "complete", [self.record(self.SAME_ID, "register"), *refs]),
            (self.CHILD, "complete", [self.record(self.SAME_ID, "register"), *refs]),
            # The same-id build phase plans no Clumps: they run on the completed Store (#606).
            (self.SAME_ID, "validate", [self.record(self.SAME_ID, "build"), *refs]),
            (self.SAME_ID, "completion-clump", [self.record(self.SAME_ID, "complete"), *self.ld]),
            (self.SAME_ID, "completion-validate", [self.record(self.SAME_ID, "completion-clump"), *refs, *self.ld]),
            (self.CHILD, "clump", [self.record(self.CHILD, "complete"), *self.ld]),
            (self.CHILD, "validate", [self.record(self.CHILD, "clump"), *refs, *self.ld]),
        ):
            with self.subTest(store_id=store_id, step=step):
                self.assert_rule_inputs(dry_run.stdout, self.record(store_id, step), inputs)
        self.assertEqual(list(self.artifacts.iterdir()), [])

    def test_a_missing_y_store_is_refused_by_the_clump_rule_during_planning(self) -> None:
        self.ld[1].rmdir()
        dry_run = run_snakemake(
            [str(self.record(self.SAME_ID, "completion-clump"))],
            registry_root=self.registry, artifact_root=self.artifacts, dry_run=True,
        )
        output = dry_run.stdout + dry_run.stderr
        self.assertNotEqual(dry_run.returncode, 0, output)
        self.assertIn("MissingInputException", output)
        self.assertIn(str(self.ld[1]), output)
        self.assertIn(str(self.record(self.SAME_ID, "completion-clump")), output)
        self.assertEqual(list(self.artifacts.iterdir()), [])

    def test_pre_cpra_recipes_keep_their_existing_rule_inputs(self) -> None:
        for store_id in (self.SAME_ID, self.CHILD):
            recipe_path = self.registry / store_id / "build.yaml"
            recipe = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
            for phase in ("build", "complete"):
                if phase in recipe:
                    del recipe[phase]["options"]["byte-genome"]
                    del recipe[phase]["options"]["dbsnp"]
            del recipe["post"]["ld_stores_y"]
            del recipe["post"]["ld_stores_mt"]
            recipe_path.write_text(yaml.safe_dump(recipe), encoding="utf-8")

        dry_run = run_snakemake(
            [self.SAME_ID, self.CHILD],
            registry_root=self.registry, artifact_root=self.artifacts, dry_run=True,
        )
        self.assertEqual(dry_run.returncode, 0, dry_run.stdout + dry_run.stderr)
        for store_id, step, predecessor in (
            (self.SAME_ID, "complete", self.record(self.SAME_ID, "register")),
            (self.CHILD, "complete", self.record(self.SAME_ID, "register")),
            (self.SAME_ID, "validate", self.record(self.SAME_ID, "build")),
            (self.SAME_ID, "completion-clump", self.record(self.SAME_ID, "complete")),
            (self.SAME_ID, "completion-validate", self.record(self.SAME_ID, "completion-clump")),
            (self.CHILD, "validate", self.record(self.CHILD, "clump")),
        ):
            with self.subTest(store_id=store_id, step=step):
                self.assert_rule_inputs(dry_run.stdout, self.record(store_id, step), [predecessor])


if __name__ == "__main__":
    unittest.main()
