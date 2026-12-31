"""Planning an accepted Hybrid Increment Bundle for the Registry route (#560)."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import yaml

from ogstores import bundle, increment, paths, run
from ogstores.increment_plan import (
    IncrementPlan, declared_increment_references, plan_increment, same_but_build_workers,
)
from test_cpra_source_record import DBSNP_PINS, FINGERPRINT, FORM, SHA, TABLE, dense_attestation
from test_increments import (
    ERRATUM, FAULT, SOURCE_RECORD, STORE_ID, accept, dense_validation, materialise_work, repaired, row, write_hybrid_bundle, write_increment, write_mixed_increment,
)


class TestIncrementPlan(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.artifacts = self.root / "artifacts"
        self.registry = self.root / "stores"
        self.bundle_root = write_hybrid_bundle(self.registry)
        self.recipe = yaml.safe_load((self.bundle_root / "build.yaml").read_text())
        self.variant_reference = self.root / "variants.tsv"
        self.panel = self.root / "reference-panel"
        self.ld = {key: self.root / key for key in ("ordinary", "y", "mt")}
        self.recipe["build"]["options"] = {
            "source-assembly": "hg38",
            "variant-reference": str(self.variant_reference),
            "on-rsid-conflict": "drop",
        }
        self.recipe["complete"]["options"]["ld-panel"] = str(self.panel)
        self.recipe["post"].update({
            "clumps": True, "ld_stores": {"EUR": str(self.ld["ordinary"])},
            "ld_stores_y": {"EUR": str(self.ld["y"])}, "ld_stores_mt": {"EUR": str(self.ld["mt"])},
        })
        self.write_recipe()
        materialise_work(self.bundle_root, self.artifacts)

    def write_recipe(self) -> None:
        (self.bundle_root / "build.yaml").write_text(yaml.safe_dump(self.recipe))

    def load(self) -> bundle.Bundle:
        return bundle.load(STORE_ID, registry_root=self.registry)

    def plan(self, source_format: str = "0.3.0") -> IncrementPlan:
        return plan_increment(self.load(), 1, self.artifacts, source_format=source_format)

    def test_accepted_add_and_drop_use_dedicated_paths_and_declared_references(self) -> None:
        directory = write_increment(
            self.bundle_root, drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}]
        )
        accept(directory)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        planned = self.plan()
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})

        build, complete, check, splice = planned.steps
        self.assertEqual(
            [step.name for step in planned.steps],
            [f"increment-0001-{name}" for name in ("build", "complete", "observed-view-check", "splice")],
        )
        self.assertEqual(planned.source_manifest, directory / "analyses.tsv")
        self.assertEqual(planned.build_manifest, paths.work_dir(STORE_ID, self.artifacts) / "increments/0001/analyses.tsv")
        self.assertEqual(planned.build_exclusions, planned.build_manifest.with_suffix(".exclusions.json"))

        source = paths.store_path(STORE_ID, self.artifacts)
        staging = paths.partial_store_path(STORE_ID, self.artifacts)
        source_record = directory / increment.SOURCE_RECORD_FILE
        self.assertEqual(build.argv[:4], ["opengwasdb", "build-hybrid", str(planned.build_manifest), str(build.outputs[0])])
        self.assertIn(planned.build_manifest, build.inputs)
        self.assertIn(source, build.inputs)
        self.assertIn(source_record, build.inputs)
        self.assertIn(self.variant_reference, build.inputs)
        self.assertEqual(build.argv[build.argv.index("--increment-of") + 1], str(source))
        self.assertEqual(build.argv[build.argv.index("--source-record") + 1], str(source_record))

        self.assertEqual(complete.argv[:4], ["opengwasdb", "complete-hybrid", str(build.outputs[0]), str(complete.outputs[0])])
        self.assertIn(self.panel, complete.inputs)
        self.assertEqual(check.argv[:4], ["opengwasdb", "check-observed-view", str(build.outputs[0]), str(complete.outputs[0])])
        self.assertEqual(check.inputs, [build.outputs[0], complete.outputs[0]])
        self.assertEqual(splice.argv[:4], ["opengwasdb", "splice-release", str(source), str(staging)])
        self.assertEqual(splice.outputs, [staging])
        self.assertIn(complete.outputs[0], splice.inputs)
        for flag, expected in (
            ("--add", str(complete.outputs[0])), ("--drop", "A2"), ("--source-record", str(source_record)),
            ("--indexed-subset", "hm3=/data/hm3.txt,skip"), ("--reason", "fixture increment"),
            ("--ld-store", f"EUR={self.ld['ordinary']}"), ("--ld-store-y", f"EUR={self.ld['y']}"),
            ("--ld-store-mt", f"EUR={self.ld['mt']}"),
        ):
            self.assertEqual(splice.argv[splice.argv.index(flag) + 1], expected)
        self.assertEqual(list(splice.reference_inputs), list(self.ld.values()))
        self.assertTrue(all(path in splice.inputs for path in self.ld.values()))
        self.assertEqual(planned.splice_plan_argv, [*splice.argv, "--plan"])
        self.assertNotIn("validate", [step.argv[1] for step in planned.steps])

    def carry_not_imputed(self, named: dict[str, str], *, table: bytes | None = None) -> None:
        """The parent bundle carries a bound `sidecars/not_imputed.json` (#618); `table` replaces its bytes after binding."""
        import hashlib

        data = bundle.render_not_imputed(named)
        (self.bundle_root / "sidecars").mkdir(exist_ok=True)
        (self.bundle_root / bundle.NOT_IMPUTED_SIDECAR).write_bytes(data if table is None else table)
        self.recipe[bundle.NOT_IMPUTED_KEY] = {"sha256": hashlib.sha256(data).hexdigest()}
        self.write_recipe()

    def test_an_increments_build_may_run_at_the_workers_given_for_the_run(self) -> None:
        """Only the build's `--n-workers` follows a count given for the run; every other argument of every
        step, and the Bundle, stay as published, and the plan's comparison ignores that count alone."""
        self.recipe["build"]["options"]["n-workers"] = 10
        self.write_recipe()
        accept(write_increment(self.bundle_root, drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}]))
        before = {path: path.read_bytes() for path in self.registry.rglob("*") if path.is_file()}
        published = self.plan()
        ordinary = published.steps[0]
        self.assertEqual(ordinary.argv[ordinary.argv.index("--n-workers") + 1], "10")
        for workers in (32, 1):
            with self.subTest(workers=workers):
                planned = plan_increment(self.load(), 1, self.artifacts, source_format="0.3.0", build_workers=workers)
                build = planned.steps[0]
                self.assertEqual(build.argv[build.argv.index("--n-workers") + 1], str(workers))
                self.assertEqual(build.argv.count("--n-workers"), 1)
                self.assertTrue(same_but_build_workers(build.argv, ordinary.argv))
                self.assertNotEqual(build.argv, ordinary.argv)
                self.assertEqual([s.argv for s in planned.steps[1:]], [s.argv for s in published.steps[1:]])
                self.assertEqual(planned.splice_plan_argv, published.splice_plan_argv)
        self.assertEqual(plan_increment(self.load(), 1, self.artifacts, source_format="0.3.0", build_workers=None).steps,
                         published.steps)
        # Any other difference is a difference: another argument, or a count beside another step's command.
        changed = [*ordinary.argv]
        changed[changed.index("--on-rsid-conflict") + 1] = "keep"
        self.assertFalse(same_but_build_workers(changed, ordinary.argv))
        complete = published.steps[1].argv
        self.assertFalse(same_but_build_workers([*complete, "--n-workers", "3"], complete))
        for bad in (0, -4):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "build workers"):
                plan_increment(self.load(), 1, self.artifacts, source_format="0.3.0", build_workers=bad)
        # A published build that named no count is given one only for the run.
        del self.recipe["build"]["options"]["n-workers"]
        self.write_recipe()
        bare = self.plan().steps[0]
        given = plan_increment(self.load(), 1, self.artifacts, source_format="0.3.0", build_workers=32).steps[0]
        self.assertEqual(given.argv, [*bare.argv, "--n-workers", "32"])
        self.assertTrue(same_but_build_workers(given.argv, bare.argv))
        self.recipe["build"]["options"]["n-workers"] = 10
        self.write_recipe()
        self.assertEqual({path: path.read_bytes() for path in self.registry.rglob("*") if path.is_file()}, before)

    def test_a_replacement_is_planned_apart_from_the_drops(self) -> None:
        shutil.rmtree(self.bundle_root)
        self.bundle_root = write_hybrid_bundle(self.registry, rows=[
            row("A1"), row("A2"), row("A3"), row("X1", excluded="no_build_eligible_rows"),
            row("X2", excluded="ancestry_unassigned"),
        ])
        self.write_recipe()
        materialise_work(self.bundle_root, self.artifacts)
        accept(write_mixed_increment(self.bundle_root))
        planned = self.plan()
        self.assertEqual((planned.drops, planned.replaced, planned.readmitted), (("A2",), ("A1",), ("X1",)))
        splice = planned.steps[-1]
        dropped = [splice.argv[i + 1] for i, flag in enumerate(splice.argv) if flag == "--drop"]
        # The engine reads an add whose id is also dropped as a replacement (ADR 0112 §1).
        self.assertEqual(dropped, ["A2", "A1"])
        self.assertIn("--add", splice.argv)

    def test_a_replacement_of_a_name_the_parents_table_holds_is_refused_by_name(self) -> None:
        shutil.rmtree(self.bundle_root)
        self.bundle_root = write_hybrid_bundle(self.registry, rows=[
            row("A1"), row("A2"), row("A3"), row("X1", excluded="no_build_eligible_rows"),
        ])
        self.write_recipe()
        self.carry_not_imputed({"A1": "sparse source (fixture)"})
        materialise_work(self.bundle_root, self.artifacts)
        accept(write_mixed_increment(self.bundle_root))
        with self.assertRaises(ValueError) as raised:
            self.plan()
        self.assertIn("replaces A1", str(raised.exception))

    def test_an_increment_disjoint_from_the_parents_table_is_planned_without_it(self) -> None:
        """The parent's table describes the parent: an Increment admitting none of its names is not given it (#618)."""
        accept(write_increment(self.bundle_root))
        without = self.plan()
        self.carry_not_imputed({"A1": "n column counts studies (fixture)"})
        planned = self.plan()
        staged = paths.not_imputed_path(STORE_ID, self.artifacts)
        for step in planned.steps:
            self.assertNotIn("--not-imputed", step.argv)
            self.assertNotIn(staged, step.inputs)
        self.assertEqual(planned, without)

    def test_an_increment_admitting_a_name_the_parents_table_holds_is_refused(self) -> None:
        """An overlap is never resolved by copying the parent's decision to the Increment (#618)."""
        self.carry_not_imputed({"A1": "n column counts studies (fixture)", "N1": "n column counts studies (fixture)"})
        accept(write_increment(self.bundle_root))
        with self.assertRaisesRegex(ValueError, r"admits N1.*not_imputed.json"):
            self.plan()

    def test_a_name_for_an_increments_excluded_row_is_refused_by_the_folded_contract(self) -> None:
        """R1 is an excluded audit row: nothing builds it, so the folded bundle's own check refuses the name."""
        self.carry_not_imputed({"A1": "n column counts studies (fixture)", "R1": "n column counts studies (fixture)"})
        accept(write_increment(self.bundle_root))
        with self.assertRaisesRegex(ValueError, "names R1, which this release does not build"):
            self.plan()

    def test_the_parents_binding_is_validated_before_anything_is_planned(self) -> None:
        for name, carry, refusal in (
            ("edited table", lambda: self.carry_not_imputed({"A1": "r"}, table=b'{"A1": "edited"}\n'), "binds"),
            ("blank reason", lambda: self.carry_not_imputed({"A1": "r"}, table=b'{"A1": " "}\n'), "binds"),
            ("unbound table", lambda: self.unbind(), "does not bind"),
        ):
            with self.subTest(name):
                carry()
                accept(write_increment(self.bundle_root, drops=[{"analysis_id": "A2", "reason": "fixture",
                                                                 "defect": False}], rows=[]))
                with self.assertRaisesRegex(ValueError, refusal):
                    self.plan()
                shutil.rmtree(self.bundle_root / "increments")

    def unbind(self) -> None:
        self.carry_not_imputed({"A1": "r"})
        del self.recipe[bundle.NOT_IMPUTED_KEY]
        self.write_recipe()

    def test_an_explicit_not_imputed_option_at_the_staged_path_reaches_the_increment(self) -> None:
        """Only the bundle's declaration makes the staged path carried: an explicit file there is kept (#618)."""
        staged = paths.not_imputed_path(STORE_ID, self.artifacts)
        self.recipe["complete"]["options"]["not-imputed"] = str(staged)
        self.write_recipe()
        accept(write_increment(self.bundle_root))
        complete = next(step for step in self.plan().steps if step.name.endswith("-complete"))
        at = complete.argv.index("--not-imputed")
        self.assertEqual(complete.argv[at + 1], str(staged))
        self.assertIn(staged, complete.inputs)

    def test_an_accepted_drop_of_a_named_analysis_is_planned(self) -> None:
        """ADR 0045: any admitted Analysis may be dropped; the fold takes it out of the table (#618)."""
        drops = [{"analysis_id": "A1", "reason": "fixture", "defect": False}]
        accept(write_increment(self.bundle_root, rows=[], drops=drops))
        without = self.plan()
        shutil.rmtree(self.bundle_root / "increments")
        self.carry_not_imputed({"A1": "n column counts studies (fixture)"})
        accept(write_increment(self.bundle_root, rows=[], drops=drops))
        self.assertEqual(self.plan(), without)

    def test_a_drop_only_increment_with_a_valid_table_is_planned_as_before(self) -> None:
        drops = [{"analysis_id": "A2", "reason": "fixture", "defect": False}]
        accept(write_increment(self.bundle_root, rows=[], drops=drops))
        without = self.plan()
        shutil.rmtree(self.bundle_root / "increments")
        self.carry_not_imputed({"A1": "n column counts studies (fixture)"})
        accept(write_increment(self.bundle_root, rows=[], drops=drops))
        self.assertEqual(self.plan(), without)

    def test_drop_without_admitted_additions_has_no_build_completion_or_check(self) -> None:
        directory = write_increment(
            self.bundle_root, rows=[row("X2", excluded="no_build_eligible_rows")],
            drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}],
        )
        accept(directory)
        planned = self.plan()
        self.assertIsNone(planned.source_manifest)
        self.assertIsNone(planned.build_manifest)
        self.assertEqual([step.argv[1] for step in planned.steps], ["splice-release"])
        self.assertNotIn("--add", planned.steps[0].argv)

    def test_refuses_accepted_increment_without_an_effective_membership_change(self) -> None:
        directory = write_increment(self.bundle_root, rows=[row("X2", excluded="no_build_eligible_rows")])
        accept(directory)
        with self.assertRaisesRegex(ValueError, "no admitted additions or drops"):
            self.plan()

    def test_refuses_fold_of_linked_analyses_without_mutating_the_target(self) -> None:
        accept(write_increment(self.bundle_root))
        original = self.bundle_root / "analyses.tsv"
        external = self.root / "protected-analyses.tsv"
        original.rename(external)
        original.symlink_to(external)
        before = external.read_bytes()

        with self.assertRaises(ValueError) as refused:
            self.plan()
        self.assertEqual(external.read_bytes(), before)
        self.assertRegex(str(refused.exception), "analyses.tsv.*symbolic link")

    def test_preserves_an_unrelated_read_only_link(self) -> None:
        accept(write_increment(self.bundle_root))
        referenced = self.root / "retained-reference"
        referenced.write_text("fixture reference")
        link = self.bundle_root / "reference.link"
        link.symlink_to(referenced)
        self.assertEqual(len(self.plan().steps), 4)
        self.assertEqual(referenced.read_text(), "fixture reference")
        self.assertTrue(link.is_symlink())

    def test_candidate_and_changed_attestation_refuse(self) -> None:
        directory = write_increment(self.bundle_root)
        with self.assertRaisesRegex(ValueError, "only an accepted increment"):
            self.plan()
        accept(directory)
        path = directory / increment.SOURCE_RECORD_FILE
        record = json.loads(path.read_text())
        record["attested_by"] = "Changed owner"
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "changed after the owner accepted"):
            self.plan()

    def test_cpra_add_pins_the_published_parent_and_paired_references(self) -> None:
        byte_genome = self.root / "grch38.bytes"
        dbsnp = self.root / "dbsnp"
        for phase in ("build", "complete"):
            self.recipe[phase]["options"].update({"byte-genome": str(byte_genome), "dbsnp": str(dbsnp)})
        self.write_recipe()
        refs = declared_increment_references(self.load())
        self.assertEqual(refs.build, {"byte-genome": str(byte_genome), "dbsnp": str(dbsnp)})
        self.assertEqual(refs.complete, refs.build)
        self.assertEqual(refs.ld_inputs, list(self.ld.values()))
        directory = write_increment(self.bundle_root)
        validation = self.bundle_root / "validation.yaml"
        validation.write_text(yaml.safe_dump({
            "status": "passed", "checks": {"store": "passed"},
            "observed": {"format_version": "0.4.0", "release_id": "source-release"},
        }))
        record = {
            **{name: SOURCE_RECORD[name] for name in ("indexed_subsets", "attested_by")},
            "format_version": "0.4.0",
            "store_id": STORE_ID,
            "release_id": "source-release",
            "source_assembly": "GRCh38",
            "source_fingerprint": FINGERPRINT,
            "cpra_normal_form": FORM,
            "dbsnp": {"build": "157", "reference": "GRCh38.p14", "table": TABLE,
                      "vcf_sha256": SHA, "merged_sha256": SHA},
            "dbsnp_inputs": DBSNP_PINS,
            "variant_reference_sha256": SHA,
            "reference_panel_sha256": None,
            "ld_panel_digest": SHA,
        }
        record["evidence"] = {
            **{name: "fixture receipt" for name in record if name != "attested_by"},
            "indexed_subsets": SOURCE_RECORD["evidence"]["indexed_subsets"],
        }
        attestation = directory / increment.SOURCE_RECORD_FILE
        attestation.write_text(json.dumps(record))
        accept(directory)

        build, complete, check, splice = self.plan(source_format="0.4.0").steps
        parent = paths.store_path(STORE_ID, self.artifacts)
        for step in (build, complete):
            self.assertEqual(step.argv[step.argv.index("--increment-of") + 1], str(parent))
            self.assertIn(parent, step.inputs)
        for step in (build, complete, splice):
            for flag, resource in (("--byte-genome", byte_genome), ("--dbsnp", dbsnp)):
                self.assertEqual(step.argv[step.argv.index(flag) + 1], str(resource))
                self.assertIn(resource, step.inputs)
                self.assertIn(resource, step.reference_inputs)
        self.assertEqual(complete.argv[2:4], [str(build.outputs[0]), str(complete.outputs[0])])
        self.assertEqual(check.argv[2:4], complete.argv[2:4])
        self.assertEqual(splice.argv[splice.argv.index("--add") + 1], str(complete.outputs[0]))
        self.assertEqual(splice.argv[splice.argv.index("--source-record") + 1], str(attestation))
        parent_option = complete.argv.index("--increment-of")
        for suffix in ([], ["--increment-of", str(self.root / "other-store")]):
            tampered = replace(complete, argv=complete.argv[:parent_option] + suffix)
            with self.assertRaisesRegex(ValueError, "invalid Increment Completion parent"):
                run.execute_step(tampered, STORE_ID, artifact_root=self.artifacts)
        self.assertFalse(complete.outputs[0].exists())
        with self.assertRaisesRegex(ValueError, "declares CPRA inputs"):
            self.plan()

        self.recipe["complete"]["options"]["dbsnp"] = str(self.root / "other-dbsnp")
        self.write_recipe()
        with self.assertRaisesRegex(ValueError, "same path"):
            declared_increment_references(self.load())

    def test_refuses_recipe_override_of_accepted_attestation(self) -> None:
        directory = write_increment(self.bundle_root)
        accept(directory)
        self.recipe["build"]["options"]["source-record"] = str(self.root / "other-record.json")
        self.write_recipe()
        with self.assertRaisesRegex(ValueError, "source-record"):
            self.plan()

    def test_refs_in_inline_writer_options_are_inputs(self) -> None:
        accept(write_increment(self.bundle_root))
        self.recipe["build"]["options"].pop("variant-reference")
        self.recipe["build"]["options"][f"variant-reference={self.variant_reference}"] = True
        self.recipe["complete"]["options"].pop("ld-panel")
        self.recipe["complete"]["options"][f"ld-panel={self.panel}"] = True
        self.write_recipe()

        build, complete, *_ = self.plan(source_format="0.3.1").steps
        self.assertIn(self.variant_reference, build.inputs)
        self.assertIn(self.panel, complete.inputs)

    def test_an_increment_cannot_use_an_external_eaf_reference(self) -> None:
        accept(write_increment(self.bundle_root))
        self.recipe["build"]["options"]["eaf-reference"] = str(self.root / "other-eaf")
        self.write_recipe()
        with self.assertRaisesRegex(ValueError, "EAF Baselines"):
            self.plan()

    def test_refuses_increment_work_link_to_the_published_build_manifest_area(self) -> None:
        accept(write_increment(self.bundle_root))
        work = paths.work_dir(STORE_ID, self.artifacts)
        increments = work / "increments"
        increments.mkdir()
        (increments / "0001").symlink_to(work, target_is_directory=True)
        canonical = paths.build_manifest_path(STORE_ID, self.artifacts)
        before = canonical.read_bytes()

        with self.assertRaisesRegex(ValueError, "writable path.*symbolic link"):
            self.plan()
        self.assertEqual(canonical.read_bytes(), before)

    def test_refuses_partial_store_link_to_the_published_store(self) -> None:
        accept(write_increment(self.bundle_root))
        published = paths.store_path(STORE_ID, self.artifacts)
        published.mkdir()
        target = published / "manifest.json"
        target.write_text("published fixture")
        partial = paths.partial_store_path(STORE_ID, self.artifacts)
        partial.symlink_to(published, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "writable path.*symbolic link"):
            self.plan()
        self.assertEqual(target.read_text(), "published fixture")

    def test_refuses_destination_link_outside_artifact_root(self) -> None:
        directory = write_increment(self.bundle_root)
        accept(directory)
        elsewhere = self.root / "unexpected"
        elsewhere.mkdir()
        area = paths.store_dir(STORE_ID, self.artifacts) / "increments"
        area.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "resolves outside"):
            self.plan()
        self.assertEqual(list(elsewhere.iterdir()), [])


class TestDenseIncrementPlan(unittest.TestCase):
    """The Increment of a Reference-Completed Dense Store, on the Store's own axis (opengwasdb ADR 0125)."""

    DROP = {"analysis_id": "A2", "reason": "fixture", "defect": False}

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.artifacts, self.registry = self.root / "artifacts", self.root / "stores"
        self.bundle_root = write_hybrid_bundle(self.registry, layout="dense")
        dense_validation(self.bundle_root)
        self.genome, self.dbsnp, self.panel = (self.root / name for name in ("genome", "dbsnp", "panel"))
        self.ld = {key: self.root / key for key in ("ordinary", "y", "mt")}
        recipe = yaml.safe_load((self.bundle_root / "build.yaml").read_text())
        for phase in ("build", "complete"):
            recipe[phase]["options"].update({"byte-genome": str(self.genome), "dbsnp": str(self.dbsnp)})
        recipe["build"]["options"].update({"variant-reference": str(self.root / "axis.txt"), "n-workers": 16})
        recipe["build"]["variant_reference"] = {"output": str(self.root / "axis.txt")}  # extracted before the build
        recipe["complete"]["options"]["ld-panel"] = str(self.panel)
        recipe["post"].update({"clumps": True, "ld_stores": {"EUR": str(self.ld["ordinary"])},
                               "ld_stores_y": {"EUR": str(self.ld["y"])}, "ld_stores_mt": {"EUR": str(self.ld["mt"])}})
        (self.bundle_root / "build.yaml").write_text(yaml.safe_dump(recipe))
        materialise_work(self.bundle_root, self.artifacts)
        self.parent = paths.store_path(STORE_ID, self.artifacts)
        self.own_record = paths.admission_record_path(STORE_ID, self.artifacts)
        self.write_admission(self.own_record)

    @staticmethod
    def write_admission(path: Path) -> None:
        path.mkdir(parents=True)
        (path / "admission.json").write_text("{}")

    def accepted(self, **change: object) -> Path:
        directory = write_increment(self.bundle_root, **change)
        (directory / increment.SOURCE_RECORD_FILE).write_text(json.dumps({**dense_attestation(), "indexed_subsets": {
            "hm3": {"variant_list_path": "/data/hm3.txt", "overflow_only": "refuse"}}}))
        accept(directory)
        return directory

    def plan(self, **options: object) -> IncrementPlan:
        return plan_increment(bundle.load(STORE_ID, registry_root=self.registry), 1, self.artifacts,
                              **{"source_format": "0.4.0", **options})

    @staticmethod
    def values(argv: list[str], flag: str) -> list[str]:
        return [argv[i + 1] for i, token in enumerate(argv) if token == flag]

    def test_an_add_is_built_completed_and_spliced_on_the_stores_own_axis(self) -> None:
        directory = self.accepted()
        build, complete, check, splice = self.plan().steps
        observed, completed = build.outputs[0], complete.outputs[0]
        self.assertEqual(build.argv[:4], ["opengwasdb", "build-dense-vcf", str(self.plan().build_manifest), str(observed)])
        self.assertEqual(complete.argv[:4], ["opengwasdb", "complete-dense", str(observed), str(completed)])
        self.assertEqual(check.argv[:4], ["opengwasdb", "check-observed-view", str(observed), str(completed)])
        for step in (build, complete):
            self.assertEqual(self.values(step.argv, "--increment-of"), [str(self.parent)])
            self.assertIn(self.parent, step.inputs)
        # The axis is the Store's own, so the Variant Reference its build took is not given again.
        self.assertNotIn("--variant-reference", build.argv)
        self.assertNotIn(self.root / "axis.txt", build.inputs)
        self.assertIn(self.panel, complete.inputs)
        for flag, expected in (
            ("--add", str(completed)), ("--source-record", str(directory / increment.SOURCE_RECORD_FILE)),
            ("--indexed-subset", "hm3=/data/hm3.txt,refuse"), ("--byte-genome", str(self.genome)),
            ("--dbsnp", str(self.dbsnp)), ("--ld-store", f"EUR={self.ld['ordinary']}"),
            ("--ld-store-y", f"EUR={self.ld['y']}"), ("--ld-store-mt", f"EUR={self.ld['mt']}"),
        ):
            self.assertEqual(self.values(splice.argv, flag), [expected])
        self.assertEqual(self.values(splice.argv, "--admission-record"), [])  # an add takes the totals as they are
        given = self.plan(build_workers=40).steps[0].argv
        self.assertEqual(self.values(given, "--n-workers"), ["40"])
        self.assertTrue(same_but_build_workers(given, build.argv))
        self.assertFalse(same_but_build_workers(["opengwasdb", "build-hybrid", *build.argv[2:]], build.argv))
        with self.assertRaisesRegex(ValueError, "splices a Dense release of format 0.4.0 only"):
            self.plan(source_format="0.3.0")

    def test_an_increment_brings_the_first_sidecars_of_a_bundle_that_has_none(self) -> None:
        """OGS-00009's bundle has no `sidecars/`, so the fold's private copy makes the directory (#647)."""
        shutil.rmtree(self.bundle_root / "sidecars")
        directory = write_increment(self.bundle_root)
        shutil.rmtree(directory / "sidecars")
        (directory / "sidecars").mkdir()
        (directory / "sidecars" / increment.SOURCE_LIFTS_NAME).write_text("\t".join(bundle.SOURCE_LIFTS_COLUMNS) + "\n")
        (directory / increment.SOURCE_RECORD_FILE).write_text(json.dumps({**dense_attestation(), "indexed_subsets": {
            "hm3": {"variant_list_path": "/data/hm3.txt", "overflow_only": "refuse"}}}))
        accept(directory)
        self.assertEqual(len(self.plan().steps), 4)
        self.assertFalse((self.bundle_root / "sidecars").exists())

    def test_a_drop_or_a_replacement_takes_every_builds_admission_record_oldest_first(self) -> None:
        """A Dense release holds only its Admission totals, so the records its builds wrote say whose they are."""
        register = paths.record_path(STORE_ID, "completion-register", self.artifacts)
        register.parent.mkdir(parents=True)
        register.write_text(json.dumps({"step": "completion-register", "increments": [
            {"increment": 1, "added": ["A1"]}, {"increment": 2, "added": []}, {"increment": 3, "added": ["A2"]}]}))
        kept = [paths.work_dir(STORE_ID, self.artifacts) / "increments" / n / "admission" for n in ("0001", "0003")]
        records = patch("ogstores.amendment.increment_changes", return_value=[])  # those Increments' bundles are not here
        self.enterContext(records)
        self.accepted(rows=[], drops=[self.DROP])
        with self.assertRaises(ValueError) as refused:
            self.plan()
        for number, path in (("0001", kept[0]), ("0003", kept[1])):
            self.assertIn(f"Increment {number}'s build: {path}", str(refused.exception))
        self.assertNotIn("0002", str(refused.exception))  # it added nothing, so no build of it counted anything
        self.assertNotIn(str(self.own_record), str(refused.exception))
        for path in kept:
            self.write_admission(path)
        (splice,) = self.plan().steps
        self.assertEqual(self.values(splice.argv, "--admission-record"), [str(p) for p in (self.own_record, *kept)])
        self.assertTrue({self.own_record, *kept} <= set(splice.inputs))
        # A forced rebuild folds them all into one build, and its register record lists no increment.
        register.write_text(json.dumps({"step": "completion-register", "inputs": []}))
        self.assertEqual(self.values(self.plan().steps[-1].argv, "--admission-record"), [str(self.own_record)])
        shutil.rmtree(self.own_record)
        with self.assertRaisesRegex(ValueError, f"there is none for {STORE_ID}'s own build"):
            self.plan()

        shutil.rmtree(self.bundle_root / "increments")
        self.write_admission(self.own_record)
        self.accepted(rows=[repaired("A1")], erratum=ERRATUM, replacements=[{**FAULT, "analysis_ids": ["A1"]}])
        self.assertEqual(self.values(self.plan().steps[-1].argv, "--admission-record"), [str(self.own_record)])


if __name__ == "__main__":
    unittest.main()
