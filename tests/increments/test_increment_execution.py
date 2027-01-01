"""Accepted Increment execution records the native verdict without publishing."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from multiprocessing import get_context

import yaml
from pathlib import Path
from unittest.mock import patch

from ogstores import bundle, engine, paths, plan, release, run
from ogstores.increment_execution import IncrementExecutionRefused, stage_increment
from test_increments import (
    ERRATUM, FAULT, STORE_ID, accept, edit_increment, materialise_work, repaired, row, tsv, write_hybrid_bundle,
    write_increment, write_texts,
)
from test_cpra_source_record import DBSNP_PINS, FINGERPRINT, FORM, SEQUENCE, SHA, TABLE, dense_attestation
from test_increments import dense_validation, fixture_sources
from ogstores import increment, increment_execution


# A subprocess fixture for the Registry boundary. The native engine exercises
# the same entry point separately.
ENGINE = """import json
import sys
from pathlib import Path

command, *args = sys.argv[1:]
source = Path(args[0])
if command == "info":
    print((source / "manifest.json").read_text())
    sys.exit(0)
if command == "ld-panel-digest":
    print((source / "digest").read_text())
    sys.exit(0)
if command in {"build-hybrid", "complete-hybrid", "build-dense-vcf", "complete-dense"}:
    Path(args[1]).mkdir()
    if command.startswith("build-"):
        Path(args[args.index("--admission-record") + 1]).mkdir()
    sys.exit(0)
if command == "check-observed-view":
    passed = not (source.parent / "mismatch").exists()
    Path(args[args.index("--output") + 1]).write_text(json.dumps({"passed": passed}))
    print(json.dumps({"passed": passed, "failures": []}))
    sys.exit(0)
if command != "splice-release":
    raise SystemExit(77)
parent = json.loads((source / "manifest.json").read_text())
if Path(args[1]).exists():  # as opengwasdb's splice-release, its plan included, refuses
    sys.stderr.write(f"the destination {args[1]} already exists")
    raise SystemExit(2)
if "--plan" in args and "--add" not in args:  # the drops alone, planned before anything is built
    (source.parent / "drop-plan-argv").write_text(json.dumps(args))
    if (source.parent / "refuse-drop-plan").exists():
        sys.stderr.write("error: the source's Clumps record Y Store inputs for AFR, EAS; give --ld-store-y AFR=PATH\\n")
        raise SystemExit(1)
if "--plan" in args:
    if (source.parent / "refuse-plan").exists() and "--add" in args:
        raise SystemExit(6)
    print(json.dumps({"drop": ["A2"]}))
    sys.exit(0)
target = Path(args[1])
adds = ["N1"] if "--add" in args else []
remaining = 1 + len(adds)
lineage = {"source_release_id": parent["release_id"], "source_fingerprint": parent["fingerprint"],
           "increment_release_id": "fixture-increment" if adds else None}
if parent["primary_layout"] == "dense" and adds:
    lineage["increment_rows"] = [{"analysis_id": "N1", "rows_read": 1000, "off_axis": 25}]
    if (source.parent / "no-axis-rows").exists():
        del lineage["increment_rows"]
if parent["format_version"] == "0.4.0":
    lineage["cpra_reference_inputs"] = json.loads((source.parent / "consumed").read_text())
target.mkdir()
if adds and (source.parent / "store-analyses.tsv").exists():
    (target / "analyses.tsv").write_text((source.parent / "store-analyses.tsv").read_text())
(target / "manifest.json").write_text(json.dumps({
    **parent, "release_id": "candidate", "n_analyses": remaining, "provenance": {**parent.get("provenance", {}), "lineage": [lineage]},
}))
warning_path = source.parent / "warning"
warnings = [warning_path.read_text()] if warning_path.exists() else []
print(json.dumps({
    **lineage, "destination": str(target), "source": str(source), "release_id": "candidate",
    "n_analyses_before": 2, "n_analyses_after": remaining, "added": adds, "dropped": ["A2"],
    "validate": {"ok": True, "errors": [], "warnings": warnings},
}))
"""


# The fixture engine, with a build and completion that checkpoint beside their destination as
# opengwasdb's do: the checkpoint first, then a staging directory beside the destination, then
# the staged release recorded in the checkpoint (what an in-process failure leaves there), the
# commit, and the checkpoint's removal last. `pause-<command>-<point>` in FIXTURE_CONTROL holds it
# at a point, so a test can kill the stage there. A resume needs the staged release, as the
# engine's does: a build killed outright leaves none.
CHECKPOINTING = """
import os
import shutil
import time
control = Path(os.environ["FIXTURE_CONTROL"])
with (control / "calls").open("a") as log:
    log.write(" ".join([command, *[a for a in args if a in ("--resume", "--plan")]]) + "\\n")

def pause(point):
    if (control / f"pause-{command}-{point}").exists():
        (control / "paused.tmp").write_text(point)
        (control / "paused.tmp").replace(control / "paused")
        time.sleep(60)

def resume(checkpoint, out):
    if not (checkpoint / "staged").is_dir():
        sys.stderr.write(f"The checkpoint at {checkpoint} holds no staged release to resume")
        sys.exit(1)
    (checkpoint / "staged").rename(out)
    shutil.rmtree(checkpoint)
    sys.exit(0)

if command == "complete-hybrid-resume":
    resume(source, source.with_name(source.name[1:-len(".checkpoint")]))
if command in {"build-hybrid", "complete-hybrid"}:
    out = Path(args[1])
    checkpoint = out.with_name(f".{out.name}.checkpoint")
    if "--resume" in args:
        resume(checkpoint, out)
    if checkpoint.exists():
        sys.stderr.write(f"A checkpoint directory already exists at {checkpoint}. Use --overwrite to discard it.")
        sys.exit(1)
    checkpoint.mkdir()
    (checkpoint / "build_params.json").write_text("{}")
    pause("checkpoint")
    work = out.with_name(f".{out.name}.tmp.{os.getpid()}.fixture")
    work.mkdir()
    if command == "build-hybrid":
        Path(args[args.index("--admission-record") + 1]).mkdir()
    (checkpoint / "staged").mkdir()
    pause("staged")
    work.rename(out)
    pause("committed")
    shutil.rmtree(checkpoint)
    pause("finished")
    sys.exit(0)
"""


class IncrementFixture(unittest.TestCase):
    """A validated Hybrid Release Bundle with one accepted Increment, staged by a fixture engine."""

    engine_script = ENGINE
    layout = "hybrid"

    def configure_bundle(self) -> None:
        """What a subclass's bundle declares besides, before its Store is published."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.registry = root / "fixture-checkout" / "stores"
        self.artifacts = root / "artifacts"
        serving = root / "serving"
        serving_registry = root / "serving-checkout" / "stores"
        serving.mkdir()
        serving_registry.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            paths.SERVING_ARTIFACT_ROOT_ENV: str(serving),
            paths.SERVING_REGISTRY_ROOT_ENV: str(serving_registry),
        }))

        self.bundle_root = write_hybrid_bundle(self.registry, layout=self.layout)
        self.configure_bundle()
        materialise_work(self.bundle_root, self.artifacts)
        self.change = write_increment(self.bundle_root, rows=[], drops=[
            {"analysis_id": "A2", "reason": "fixture", "defect": False},
        ])
        accept(self.change)
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        completion = next(step for step in plan.plan(loaded, self.artifacts) if step.name == "complete")
        record = paths.record_path(STORE_ID, "complete", self.artifacts)
        run.write_record_atomically({"planned_argv": completion.argv}, record)
        self.register_record = paths.record_path(STORE_ID, "completion-register", self.artifacts)
        run.write_record_atomically({"success": True, "inputs": [str(record)]}, self.register_record)
        self.parent = paths.store_path(STORE_ID, self.artifacts)
        self.parent.mkdir()
        self.parent_manifest = self.parent / "manifest.json"
        self.parent_manifest.write_text(json.dumps({
            "store_id": STORE_ID, "format_version": "0.3.1", "primary_layout": "hybrid",
            "completion_state": "reference_completed", "association_coverage": "gwas",
            "release_id": "parent", "n_analyses": 2, "fingerprint": {"sha256": "9" * 64},
        }), encoding="utf-8")
        self.exe = root / "opengwasdb"
        self.exe.write_text(f"#!{sys.executable}\n" + self.engine_script, encoding="utf-8")
        self.exe.chmod(0o755)
        self.enterContext(patch("ogstores.runtime.verify_runtime_for_commands", return_value=engine.EngineIdentity(
            str(self.exe), "f" * 40, "fixture",
        )))
        # The fixture is a format-0.3.1 Store; the active runtime is CPRA's 0.4.0, which needs a Byte
        # Genome and a dbSNP table. These tests are of the registry boundary, so they run as 0.3.0's.
        self.enterContext(patch("ogstores.runtime.REQUIRED_FORMAT_VERSION", "0.3.0"))
        self.enterContext(patch("ogstores.run.get_opengwasdb_revision", return_value="f" * 40))
        self.enterContext(patch("ogstores.run.get_opengwasdb_version", return_value="fixture"))
        self.enterContext(fixture_sources())

    def configure_addition(self) -> None:
        from shutil import rmtree

        rmtree(self.change)
        self.change = write_increment(self.bundle_root, drops=[
            {"analysis_id": "A2", "reason": "fixture", "defect": False},
        ])
        accept(self.change)
        build_file = self.bundle_root / "build.yaml"
        build = yaml.safe_load(build_file.read_text(encoding="utf-8"))
        build["build"]["options"]["variant-reference"] = str(self.artifacts / "variants.tsv")
        build_file.write_text(yaml.safe_dump(build), encoding="utf-8")

    #: The run's `--build-workers`, where a test gives one.
    build_workers: int | None = None

    def stage(self):
        if self.build_workers is None:
            return stage_increment(STORE_ID, 1, artifact_root=self.artifacts, registry_root=self.registry)
        return stage_increment(STORE_ID, 1, artifact_root=self.artifacts, registry_root=self.registry,
                               build_workers=self.build_workers)


class TestIncrementExecution(IncrementFixture):

    def test_increment_lease_survives_stage_parent_death_until_supervisor_teardown(self) -> None:
        started = self.parent.parent / "lease-supervisor"
        original = self.exe.read_text()
        fixture = """if "--plan" in args and "increment-drop-plan-" not in args[1]:
    import os
    import time
    ready = source.parent / "lease-supervisor"
    temporary = ready.with_suffix(".tmp")
    temporary.write_text(str(os.getppid()))
    temporary.replace(ready)
    time.sleep(60)
"""
        self.exe.write_text(original.replace('if "--plan" in args:\n', fixture))
        child = get_context("fork").Process(target=self.stage)
        child.start()
        supervisor = None
        lock_root = paths.increment_locks_root(self.artifacts)
        try:
            deadline = time.monotonic() + 10
            while not started.exists() and child.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(started.exists(), "the actual Step supervisor did not start")
            supervisor = int(started.read_text())
            os.kill(supervisor, signal.SIGSTOP)
            child.kill()
            child.join(5)
            self.assertEqual(child.exitcode, -signal.SIGKILL)
            self.assertIsNotNone(release.lock_holder(STORE_ID, lock_root))
        finally:
            if child.is_alive():
                child.kill()
                child.join()
            if supervisor is not None:
                os.kill(supervisor, signal.SIGCONT)
        deadline = time.monotonic() + 5
        while release.lock_holder(STORE_ID, lock_root) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(release.lock_holder(STORE_ID, lock_root))

    def test_native_argv_and_successful_verdict_are_captured_without_publication(self) -> None:
        watch = (self.parent_manifest, self.register_record, self.bundle_root / "validation.yaml",
                 paths.build_manifest_path(STORE_ID, self.artifacts))
        before = {p: p.read_bytes() for p in watch}
        receipt = self.stage()
        self.assertEqual({p: p.read_bytes() for p in watch}, before)
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(receipt.report["dropped"], ["A2"])
        self.assertEqual(receipt.splice_plan.argv, receipt.records[0].argv + ["--plan"])
        self.assertEqual(receipt.records[0].argv[2], str(self.parent))
        self.assertEqual(receipt.records[0].argv[3], str(receipt.candidate))
        self.assertTrue(receipt.candidate.is_dir())
        self.assertEqual(run.read_record(Path(receipt.records[0].record_path)), receipt.records[0].to_dict())
        self.assertFalse(paths.publication_marker(STORE_ID, self.artifacts).exists())
        with self.assertRaisesRegex(IncrementExecutionRefused, "staged copy"):
            self.stage()

    def test_plan_refusal_has_a_record_and_can_retry_without_a_candidate(self) -> None:
        self.configure_addition()
        marker = self.parent.parent / "refuse-plan"
        marker.touch()
        with self.assertRaisesRegex(run.StepExecutionError, "splice-plan.*exit code 6"):
            self.stage()
        plan_record = paths.record_path(STORE_ID, "increment-0001-splice-plan", self.artifacts)
        self.assertFalse(run.read_record(plan_record)["success"])
        self.assertFalse(paths.partial_store_path(STORE_ID, self.artifacts).exists())
        marker.unlink()
        self.assertEqual(self.stage().status, "passed")

    def test_a_drop_the_splice_would_refuse_is_refused_before_anything_runs(self) -> None:
        """The engine's own plan of the drops, from the published Store, before the build (#647)."""
        from ogstores import publish_increment

        self.configure_addition()
        marker = self.parent.parent / "refuse-drop-plan"
        marker.touch()
        dry_run = lambda: publish_increment._dry_run(STORE_ID, 1, self.artifacts, self.registry)  # noqa: E731
        for attempt in (dry_run, self.stage):
            with self.subTest(attempt=attempt):
                with self.assertRaisesRegex(IncrementExecutionRefused, "Clumps record Y Store inputs for AFR, EAS"):
                    attempt()
                for name in ("build", "complete", "splice-plan", "splice"):
                    self.assertFalse(paths.record_path(STORE_ID, f"increment-0001-{name}", self.artifacts).exists())
                self.assertFalse(paths.partial_store_path(STORE_ID, self.artifacts).exists())
        planned = json.loads((self.parent.parent / "drop-plan-argv").read_text())
        self.assertEqual(planned[:1], [str(self.parent)])
        self.assertFalse(Path(planned[1]).exists())
        self.assertNotIn("--add", planned)
        self.assertEqual(planned[planned.index("--drop") + 1], "A2")
        self.assertIn("--source-record", planned)
        marker.unlink()
        self.assertEqual(self.stage().status, "passed")

    def test_a_completion_input_its_parent_did_not_record_is_refused_before_the_build(self) -> None:
        from ogstores.increment_execution import _refuse_completion_inputs

        dense = self.parent / "dense"
        dense.mkdir()
        (dense / "manifest.json").write_text(json.dumps({"provenance": {"completion": {
            "min_cor": 0.7, "pca_thresh": 0.9, "max_components": 200}}}))
        panel = self.artifacts.parent / "panel"
        panel.mkdir()
        (panel / "digest").write_text("d" * 64)
        source = {"provenance": {"completion": {"ancestry": "EUR", "ld_panel_digest": "d" * 64}}}
        argv = ["opengwasdb", "complete-hybrid", "in", "out", "--ld-panel", str(panel), "--ancestry", "EUR",
                "--max-components", "200", "--byte-genome", "genome.bytes"]
        _refuse_completion_inputs(argv, self.parent, source, str(self.exe))
        for changed, refusal in (
            ({"--ancestry": "AFR"}, "--ancestry AFR is not the parent's completion ancestry EUR"),
            ({"--max-components": "100"}, "--max-components 100 is not the parent's Dense Completion max_components"),
        ):
            with self.subTest(changed=changed):
                altered = [changed.get(argv[i - 1], token) for i, token in enumerate(argv)]
                with self.assertRaisesRegex(IncrementExecutionRefused, refusal):
                    _refuse_completion_inputs(altered, self.parent, source, str(self.exe))
        (panel / "digest").write_text("e" * 64)
        with self.assertRaisesRegex(IncrementExecutionRefused, f"has digest {'e' * 64}, not the parent's {'d' * 64}"):
            _refuse_completion_inputs(argv, self.parent, source, str(self.exe))

    def test_unaccepted_warning_refuses_with_candidate_and_evidence_retained(self) -> None:
        (self.parent.parent / "warning").write_text("new exact warning", encoding="utf-8")
        with self.assertRaisesRegex(IncrementExecutionRefused, "new exact warning"):
            self.stage()
        self.assertTrue(paths.partial_store_path(STORE_ID, self.artifacts).is_dir())
        self.assertTrue(paths.record_path(STORE_ID, "increment-0001-splice", self.artifacts).is_file())
        self.assertFalse(paths.publication_marker(STORE_ID, self.artifacts).exists())


    def test_warning_acceptance_record_applies_by_exact_message(self) -> None:
        warning = "new exact warning"
        (self.parent.parent / "warning").write_text(warning, encoding="utf-8")
        edit_increment(self.change, accepted_warnings=[
            {"message": warning, "accepted_by": "Owner Name", "accepted_at": "2026-11-30T22:00:00Z"},
        ])
        receipt = self.stage()
        self.assertEqual(receipt.status, "passed_with_warnings")
        self.assertEqual(receipt.warnings, [warning])

    def test_another_accepted_payload_does_not_authorize_the_completed_splice(self) -> None:
        execute = run.execute_step

        def change_after_splice(step, *args, **kwargs):
            receipt = execute(step, *args, **kwargs)
            if step.name.endswith("-splice"):
                edit_increment(self.change, reason="same Analysis IDs, newly accepted payload")
                accept(self.change)
            return receipt

        with patch("ogstores.run.execute_step", side_effect=change_after_splice):
            with self.assertRaisesRegex(IncrementExecutionRefused, "accepted Increment changed"):
                self.stage()
        self.assertTrue(paths.partial_store_path(STORE_ID, self.artifacts).is_dir())
        self.assertFalse(paths.publication_marker(STORE_ID, self.artifacts).exists())


    def test_addition_runs_each_private_step_and_preflight(self) -> None:
        self.configure_addition()
        receipt = self.stage()
        self.assertEqual(receipt.report["added"], ["N1"])
        self.assertEqual(
            [entry.argv[1] for entry in receipt.records],
            ["build-hybrid", "complete-hybrid", "check-observed-view", "splice-release"],
        )
        build, complete, check, splice = receipt.records
        self.assertEqual(build.argv[3], complete.argv[2])
        self.assertEqual(complete.argv[2:4], check.argv[2:4])
        self.assertEqual(splice.argv[splice.argv.index("--add") + 1], complete.argv[3])
        increment_root = self.parent.parent / "work" / "increments" / "0001"
        self.assertEqual(Path(build.argv[2]), increment_root / "analyses.tsv")
        self.assertIn("N1", Path(build.argv[2]).read_text(encoding="utf-8"))
        self.assertNotIn("R1", Path(build.argv[2]).read_text(encoding="utf-8"))

    def configure_replacement(self, source: bytes, declared: bytes, **changes: str) -> Path:
        """An increment replacing A1 from a repaired file holding `source`, declared as the file holding `declared`."""
        import hashlib
        from shutil import rmtree

        self.configure_addition()
        rmtree(self.change)
        repaired_file = self.artifacts.parent / "repaired-A1.tsv"
        repaired_file.write_bytes(source)
        a1 = repaired("A1", source_file=str(repaired_file), checksum=hashlib.sha256(declared).hexdigest(), **changes)
        inputs = ["checksum", *changes]
        self.change = write_increment(self.bundle_root, rows=[row("N1"), a1], erratum=ERRATUM,
                                      replacements=[{**FAULT, "repaired": inputs, "analysis_ids": ["A1"]}])
        b = bundle.load(STORE_ID, registry_root=self.registry)
        write_texts(self.change, increment.superseded(b, increment.get(b, 1)))
        accept(self.change)
        return repaired_file

    def test_a_replacement_is_built_only_from_the_source_it_declares(self) -> None:
        self.configure_replacement(b"the original bytes\n", b"the repaired bytes\n")
        with self.assertRaisesRegex(IncrementExecutionRefused, "the replacement of 'A1' declares its "
                                    "source .* as sha256 .*, but it hashes to"):
            self.stage()
        self.assertFalse(paths.record_path(STORE_ID, "increment-0001-build", self.artifacts).exists())

    def test_an_addition_is_built_only_from_the_source_it_declares(self) -> None:
        from shutil import rmtree

        self.configure_addition()
        rmtree(self.change)
        source = self.artifacts.parent / "N1.tsv"
        source.write_bytes(b"aN1")  # the bytes `row` declares
        self.change = write_increment(self.bundle_root, rows=[{**row("N1"), "source_file": str(source)}])
        accept(self.change)
        source.write_bytes(b"a file made again at the same path\n")
        with self.assertRaisesRegex(IncrementExecutionRefused, "the addition of 'N1' declares its source .* as "
                                    "sha256 .*, but it hashes to"):
            self.stage()
        self.assertFalse(paths.record_path(STORE_ID, "increment-0001-build", self.artifacts).exists())

    def test_an_addition_declared_by_md5_is_held_to_its_md5(self) -> None:
        import hashlib
        from shutil import rmtree

        self.configure_addition()
        rmtree(self.change)
        source = self.artifacts.parent / "N1.tsv"
        source.write_bytes(b"aN1")
        self.change = write_increment(self.bundle_root, rows=[{
            **row("N1"), "source_file": str(source), "checksum_algorithm": "md5",
            "checksum": hashlib.md5(b"aN1").hexdigest()}])
        accept(self.change)
        change = increment.get(bundle.load(STORE_ID, registry_root=self.registry), 1)
        increment_execution._require_declared_sources(change)
        source.write_bytes(b"other bytes")
        with self.assertRaisesRegex(IncrementExecutionRefused, "the addition of 'N1' declares its source .* as md5"):
            increment_execution._require_declared_sources(change)

    def test_a_scale_only_replacement_is_built_only_from_the_bytes_accepted(self) -> None:
        """A repair that keeps its source's checksum: the file at the accepted path changes after acceptance."""
        from shutil import rmtree

        self.configure_addition()
        rmtree(self.change)
        source = self.artifacts.parent / "A1-rescaled.tsv"
        source.write_bytes(b"aA1")  # the bytes the bundle's A1 checksum names (`row`)
        a1 = {**row("A1"), "source_file": str(source), "original_sd_method": "estimated_from_source_maf"}
        self.change = write_increment(self.bundle_root, rows=[row("N1"), a1], erratum=ERRATUM, replacements=[
            {**FAULT, "repaired": ["original_sd_method"], "analysis_ids": ["A1"]}])
        b = bundle.load(STORE_ID, registry_root=self.registry)
        write_texts(self.change, increment.superseded(b, increment.get(b, 1)))
        accept(self.change)
        self.assertEqual(bundle.check(bundle.load(STORE_ID, registry_root=self.registry),
                                      registry_root=self.registry), [])
        source.write_bytes(b"the superseded source, restored at the same path\n")
        with self.assertRaisesRegex(IncrementExecutionRefused, "the replacement of 'A1' declares its source .* as "
                                    "sha256 .*, but it hashes to"):
            self.stage()
        self.assertFalse(paths.record_path(STORE_ID, "increment-0001-build", self.artifacts).exists())

    def test_the_staged_store_holds_the_replacement_as_declared(self) -> None:
        self.configure_replacement(b"the repaired bytes\n", b"the repaired bytes\n",
                                   original_sd_method="estimated_from_source_maf")
        (self.parent.parent / "store-analyses.tsv").write_text(tsv(
            ("analysis_index", "analysis_id", "original_sd_method"),
            [{"analysis_index": "0", "analysis_id": "A1", "original_sd_method": "declared_standardised"},
             {"analysis_index": "1", "analysis_id": "N1", "original_sd_method": "declared_standardised"}]))
        with self.assertRaisesRegex(IncrementExecutionRefused, "the staged Store holds 'A1' with "
                                    "original_sd_method 'declared_standardised', not the declared "
                                    "'estimated_from_source_maf'"):
            self.stage()

    def test_observed_view_refusal_stops_before_splice_plan(self) -> None:
        self.configure_addition()
        stores = self.parent.parent / "increments" / "0001"
        stores.mkdir(parents=True)
        (stores / "mismatch").touch()
        with self.assertRaisesRegex(IncrementExecutionRefused, "did not record a passing Observed View"):
            self.stage()
        self.assertFalse(paths.record_path(STORE_ID, "increment-0001-splice-plan", self.artifacts).exists())
        self.assertFalse(paths.partial_store_path(STORE_ID, self.artifacts).exists())


class TestDenseIncrementExecution(IncrementFixture):
    """A Dense Store's Increment, staged as a Hybrid's is (opengwasdb ADR 0125)."""

    layout = "dense"

    def configure_bundle(self) -> None:
        dense_validation(self.bundle_root)
        self.panel = self.artifacts.parent / "panel"
        self.panel.mkdir()
        (self.panel / "digest").write_text(SHA)
        recipe = yaml.safe_load((self.bundle_root / "build.yaml").read_text(encoding="utf-8"))
        for phase in ("build", "complete"):
            recipe[phase]["options"].update({"byte-genome": "/data/genome", "dbsnp": "/data/dbsnp"})
        recipe["complete"]["options"].update({"ld-panel": str(self.panel), "max-components": 200})
        (self.bundle_root / "build.yaml").write_text(yaml.safe_dump(recipe), encoding="utf-8")

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("ogstores.runtime.REQUIRED_FORMAT_VERSION", "0.4.0"))
        self.fingerprint = {**FINGERPRINT}
        self.parent_facts = {
            "store_id": STORE_ID, "format_version": "0.4.0", "primary_layout": "dense",
            "completion_state": "reference_completed", "association_coverage": "gwas", "release_id": "parent",
            "n_analyses": 2, "fingerprint": self.fingerprint, "cpra_normal_form": FORM, "provenance": {
                "reference_sequence": {**SEQUENCE, "sha256": "e" * 64},
                "dbsnp": {"build": "157", "reference": "GRCh38.p14", "table": TABLE,
                          "vcf": {"sha256": "c" * 64}, "merged": {"sha256": "d" * 64}},
                "completion": {"ld_panel_digest": SHA, "ancestry": "EUR", "max_components": 200},
            },
        }
        self.parent_manifest.write_text(json.dumps(self.parent_facts), encoding="utf-8")
        (self.parent.parent / "consumed").write_text(json.dumps({"byte_genome": "e" * 64, **DBSNP_PINS}))
        admission = paths.admission_record_path(STORE_ID, self.artifacts)
        admission.mkdir()
        (admission / "admission.json").write_text("{}")
        self.accept_change()

    def accept_change(self, **change: object) -> None:
        from shutil import rmtree

        rmtree(self.change)
        self.change = write_increment(self.bundle_root, **{"drops": [
            {"analysis_id": "A2", "reason": "fixture", "defect": False}], **change})
        (self.change / increment.SOURCE_RECORD_FILE).write_text(json.dumps(dense_attestation(fingerprint=self.fingerprint)))
        accept(self.change)

    def test_an_add_and_a_drop_run_each_step_and_keep_the_builds_record(self) -> None:
        receipt = self.stage()
        self.assertEqual([entry.argv[1] for entry in receipt.records],
                         ["build-dense-vcf", "complete-dense", "check-observed-view", "splice-release"])
        self.assertEqual(receipt.report["added"], ["N1"])
        planned = json.loads((self.parent.parent / "drop-plan-argv").read_text())
        self.assertIn("--admission-record", planned)  # the drops are planned with it, before anything is built
        self.assertTrue((paths.work_dir(STORE_ID, self.artifacts) / "increments/0001/admission").is_dir())

    def test_an_add_that_does_not_say_what_the_axis_lost_is_refused(self) -> None:
        (self.parent.parent / "no-axis-rows").touch()
        with self.assertRaisesRegex(IncrementExecutionRefused, "`increment_rows` does not count"):
            self.stage()
        self.assertFalse(paths.publication_marker(STORE_ID, self.artifacts).exists())

    def test_the_grids_own_completion_settings_are_held_to_and_a_hybrid_parent_is_not_its_store(self) -> None:
        self.parent_facts["provenance"]["completion"]["max_components"] = 500
        self.parent_manifest.write_text(json.dumps(self.parent_facts), encoding="utf-8")
        with self.assertRaisesRegex(IncrementExecutionRefused, "--max-components 200 is not the parent's"):
            self.stage()
        self.parent_manifest.write_text(json.dumps({**self.parent_facts, "primary_layout": "hybrid"}), encoding="utf-8")
        with self.assertRaisesRegex(IncrementExecutionRefused, "reports primary_layout='hybrid', expected 'dense'"):
            self.stage()


class TestIncrementResume(IncrementFixture):
    """An Increment stage killed outright resumes, records or refuses by its start record (#647)."""

    engine_script = ENGINE.replace(
        "command, *args = sys.argv[1:]\nsource = Path(args[0])\n",
        "command, *args = sys.argv[1:]\nsource = Path(args[0])\n" + CHECKPOINTING,
    ).replace('warning_path = source.parent / "warning"\n', 'pause("committed")\nwarning_path = source.parent / "warning"\n')

    def setUp(self) -> None:
        super().setUp()
        self.control = self.artifacts.parent / "control"
        self.control.mkdir()
        self.enterContext(patch.dict(os.environ, {"FIXTURE_CONTROL": str(self.control)}))
        self.configure_addition()
        build_file = self.bundle_root / "build.yaml"
        build = yaml.safe_load(build_file.read_text(encoding="utf-8"))
        build["build"]["options"]["checkpoint"] = True
        build_file.write_text(yaml.safe_dump(build), encoding="utf-8")
        self.stores = self.parent.parent / "increments" / "0001"
        self.observed = self.stores / "observed.opengwasdb"
        self.checkpoint = self.stores / ".observed.opengwasdb.checkpoint"

    def calls(self) -> list[str]:
        path = self.control / "calls"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [line for line in lines if line.split()[0] in {"build-hybrid", "complete-hybrid", "complete-hybrid-resume"}
                or line == "splice-release"]

    def kill_at(self, command: str, point: str) -> None:
        """SIGKILL the stage while its engine is held at `point`, as the rehearsal's kill did."""
        pause = self.control / f"pause-{command}-{point}"
        pause.touch()
        child = get_context("fork").Process(target=self.stage)
        child.start()
        try:
            deadline = time.monotonic() + 20
            while not (self.control / "paused").exists() and child.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue((self.control / "paused").exists(), f"the engine never reached {point}")
            child.kill()
            child.join(5)
            self.assertEqual(child.exitcode, -signal.SIGKILL)
        finally:
            if child.is_alive():
                child.kill()
                child.join()
        lock_root = paths.increment_locks_root(self.artifacts)
        deadline = time.monotonic() + 10
        while release.lock_holder(STORE_ID, lock_root) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(release.lock_holder(STORE_ID, lock_root))
        pause.unlink()
        (self.control / "paused").unlink()

    def test_a_build_killed_once_its_checkpoint_holds_its_release_resumes(self) -> None:
        import io
        from contextlib import redirect_stdout
        from ogstores import publish_increment

        self.kill_at("build-hybrid", "staged")
        leftover = list(self.stores.glob(".observed.opengwasdb.tmp.*"))
        self.assertEqual(len(leftover), 1)
        self.assertTrue(paths.release_lock_path(STORE_ID, paths.increment_locks_root(self.artifacts)).exists())
        printed = io.StringIO()
        with redirect_stdout(printed):
            publish_increment._dry_run(STORE_ID, 1, self.artifacts, self.registry)
        self.assertIn(f"resumes the checkpoint {self.checkpoint}", printed.getvalue())

        receipt = self.stage()
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "build-hybrid --resume", "complete-hybrid", "splice-release"])
        build = receipt.records[0]
        self.assertEqual(build.argv, [*build.planned_argv, "--resume"])
        self.check_publication_gate(receipt)
        self.assertFalse(self.checkpoint.exists())
        self.assertTrue(leftover[0].exists(), "a stopped engine's staging directory is left for its operator")

    def test_a_build_runs_at_the_workers_given_for_the_run_and_resumes_at_another(self) -> None:
        """An Increment's build may run at another `--n-workers` than the published build's, given for the run:
        a resumed run may give another, its Step Record keeps the count used, and publication holds every
        other argument exactly."""
        from ogstores import increment_publication
        from ogstores.increment_plan import plan_increment

        build_file = self.bundle_root / "build.yaml"
        build = yaml.safe_load(build_file.read_text(encoding="utf-8"))
        build["build"]["options"]["n-workers"] = 10
        build_file.write_text(yaml.safe_dump(build), encoding="utf-8")
        accepted = {p: p.read_bytes() for p in self.bundle_root.rglob("*") if p.is_file()}
        self.build_workers = 3
        self.kill_at("build-hybrid", "staged")
        self.build_workers = 32
        receipt = self.stage()
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "build-hybrid --resume", "complete-hybrid", "splice-release"])
        record = run.read_record(Path(receipt.records[0].record_path))
        self.assertEqual(record["argv"], [*record["planned_argv"], "--resume"])
        self.assertEqual(record["argv"][record["argv"].index("--n-workers") + 1], "32")
        published = plan_increment(bundle.load(STORE_ID, registry_root=self.registry), 1, self.artifacts,
                                   source_format="0.3.1").steps[0].argv
        self.assertEqual(published[published.index("--n-workers") + 1], "10")
        self.assertEqual({p: p.read_bytes() for p in self.bundle_root.rglob("*") if p.is_file()}, accepted)
        self.check_publication_gate(receipt)
        # Publication still refuses any other change to the build, and a count beside another step.
        b = bundle.load(STORE_ID, registry_root=self.registry)
        records = {Path(r.record_path).stem: run.read_record(Path(r.record_path)) for r in receipt.records}
        argv = [*record["argv"]]
        argv[argv.index("--variant-reference") + 1] = str(self.artifacts / "other-variants.tsv")
        complete = records["increment-0001-complete"]
        for name, altered_record in (
            ("increment-0001-build", {**record, "argv": argv}),
            ("increment-0001-complete", {**complete, "argv": [*complete["argv"], "--n-workers", "32"]}),
        ):
            with self.subTest(name=name):
                altered = {**records, name: altered_record}
                with self.assertRaisesRegex(increment_publication.IncrementPublicationRefused, "differs from its plan"):
                    increment_publication._check_recorded_steps(
                        b, increment.get(b, 1), self.artifacts, "0.3.1", altered, altered["increment-0001-splice"])

    def test_a_checkpoint_the_engine_cannot_resume_names_the_way_to_start_afresh(self) -> None:
        from ogstores import publish_increment

        self.kill_at("build-hybrid", "checkpoint")
        with self.assertRaises(run.StepExecutionError) as refused:
            self.stage()
        message = str(refused.exception)
        self.assertIn("holds no staged release", message)
        self.assertIn("--start-afresh", message)
        self.assertTrue(self.checkpoint.is_dir())

        argv = [STORE_ID, "--increment", "1", "--artifact-root", str(self.artifacts),
                "--registry-root", str(self.registry), "--start-afresh"]
        with patch.object(publish_increment, "_publish") as publish:
            self.assertEqual(publish_increment.main(argv), 0)
        publish.assert_called_once()
        self.assertFalse(self.checkpoint.exists())
        self.assertEqual(len(list(self.stores.glob(".observed.opengwasdb.checkpoint.set-aside-*"))), 1)
        receipt = self.stage()
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "build-hybrid --resume", "build-hybrid", "complete-hybrid",
                                        "splice-release"])

    def test_a_finished_build_whose_record_was_not_written_is_recorded_not_built_again(self) -> None:
        self.kill_at("build-hybrid", "finished")
        record = paths.record_path(STORE_ID, "increment-0001-build", self.artifacts)
        self.assertFalse(record.exists())
        self.assertTrue(self.observed.is_dir())
        receipt = self.stage()
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "complete-hybrid", "splice-release"])
        self.assertIn("recorded on retry", run.read_record(record)["stderr"])

    def test_a_build_killed_between_its_commit_and_its_checkpoint_removal_is_recorded(self) -> None:
        self.kill_at("build-hybrid", "committed")
        self.assertTrue(self.observed.is_dir() and self.checkpoint.is_dir())
        self.assertEqual(self.stage().status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "complete-hybrid", "splice-release"])
        self.assertEqual(len(list(self.stores.glob(".observed.opengwasdb.checkpoint.set-aside-*"))), 1)

    def test_a_completion_killed_part_way_resumes_without_building_again(self) -> None:
        self.kill_at("complete-hybrid", "staged")
        receipt = self.stage()
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "complete-hybrid", "complete-hybrid-resume", "splice-release"])
        self.assertEqual(receipt.records[1].argv[1:3],
                         ["complete-hybrid-resume", str(self.stores / ".completed.opengwasdb.checkpoint")])
        self.check_publication_gate(receipt)

    def check_publication_gate(self, receipt) -> None:
        """Publication holds every Step Record to its plan: a resume to the exact command derived from it."""
        from ogstores import increment_publication

        b = bundle.load(STORE_ID, registry_root=self.registry)
        records = {Path(r.record_path).stem: run.read_record(Path(r.record_path)) for r in receipt.records}
        increment_publication._check_recorded_steps(
            b, increment.get(b, 1), self.artifacts, "0.3.1", records, records["increment-0001-splice"])
        complete = records["increment-0001-complete"]
        for argv in ([*complete["argv"], "--n-workers", "8"], [*complete["planned_argv"], "--resume"]):
            with self.subTest(argv=argv):
                altered = {**records, "increment-0001-complete": {**complete, "argv": argv}}
                with self.assertRaisesRegex(increment_publication.IncrementPublicationRefused, "differs from its plan"):
                    increment_publication._check_recorded_steps(
                        b, increment.get(b, 1), self.artifacts, "0.3.1", altered, altered["increment-0001-splice"])
        # The resume command is accepted only from a record whose own plan is this one, but for a build's
        # worker count, which a run gives (opengwasdb-stores-643).
        build = records["increment-0001-build"]
        resumed = {**build, "argv": [*build["planned_argv"], "--resume"],
                   "planned_argv": [*build["planned_argv"], "--on-rsid-conflict", "keep"]}
        altered = {**records, "increment-0001-build": resumed}
        with self.assertRaisesRegex(increment_publication.IncrementPublicationRefused, "Recorded plan"):
            increment_publication._check_recorded_steps(
                b, increment.get(b, 1), self.artifacts, "0.3.1", altered, altered["increment-0001-splice"])

    def start_afresh(self) -> None:
        from ogstores import publish_increment

        argv = [STORE_ID, "--increment", "1", "--artifact-root", str(self.artifacts),
                "--registry-root", str(self.registry), "--start-afresh"]
        with patch.object(publish_increment, "_publish") as publish:
            self.assertEqual(publish_increment.main(argv), 0)
        publish.assert_called_once()

    def test_a_splice_killed_after_its_commit_and_before_its_record_splices_again(self) -> None:
        partial = paths.partial_store_path(STORE_ID, self.artifacts)
        self.kill_at("splice-release", "committed")
        self.assertTrue(partial.is_dir())
        self.assertFalse(paths.record_path(STORE_ID, "increment-0001-splice", self.artifacts).exists())
        receipt = self.stage()
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "complete-hybrid", "splice-release", "splice-release"])
        self.assertEqual(len(list(partial.parent.glob(f"{partial.name}.set-aside-*"))), 1)
        self.check_publication_gate(receipt)

    def test_start_afresh_after_an_unrecorded_splice_moves_it_and_builds_again(self) -> None:
        partial = paths.partial_store_path(STORE_ID, self.artifacts)
        self.kill_at("splice-release", "committed")
        self.start_afresh()
        self.assertFalse(partial.exists())
        self.assertFalse(self.observed.exists())
        self.assertEqual(self.stage().status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "complete-hybrid", "splice-release",
                                        "build-hybrid", "complete-hybrid", "splice-release"])

    def test_a_stage_killed_after_its_splice_record_finishes_without_splicing_again(self) -> None:
        child = get_context("fork").Process(target=self.stage)
        with patch.dict(os.environ, {run.KILL_AT_ENV: "increment-0001-splice-recorded"}):
            child.start()
        child.join(30)
        self.assertEqual(child.exitcode, 137)
        self.assertFalse(paths.work_dir(STORE_ID, self.artifacts).joinpath("increments/0001/stage.json").exists())
        # The recorded splice keeps its own plan record, held to this plan: a damaged one refuses.
        planned = paths.record_path(STORE_ID, "increment-0001-splice-plan", self.artifacts)
        kept = planned.read_text(encoding="utf-8")
        planned.write_text(json.dumps({**json.loads(kept), "success": False}), encoding="utf-8")
        with self.assertRaisesRegex(IncrementExecutionRefused, "plan record .* --start-afresh"):
            self.stage()
        planned.write_text(kept, encoding="utf-8")
        receipt = self.stage()
        self.assertEqual(receipt.status, "passed")
        self.assertEqual(self.calls(), ["build-hybrid", "complete-hybrid", "splice-release"])
        self.assertTrue(paths.work_dir(STORE_ID, self.artifacts).joinpath("increments/0001/stage.json").exists())
        self.check_publication_gate(receipt)

    def test_steps_another_engine_finished_are_kept_only_where_a_review_names_them(self) -> None:
        """The splice needed a later engine than its build and completion ran under (#647)."""
        child = get_context("fork").Process(target=self.stage)
        with patch.dict(os.environ, {run.KILL_AT_ENV: "increment-0001-splice-plan-started"}):
            child.start()
        child.join(30)
        built = ["build-hybrid", "complete-hybrid"]
        self.assertEqual(self.calls(), built)
        later = "e" * 40
        self.enterContext(patch("ogstores.runtime.verify_runtime_for_commands", return_value=engine.EngineIdentity(
            str(self.exe), later, "fixture")))
        self.enterContext(patch("ogstores.run.get_opengwasdb_revision", return_value=later))
        receipt = self.control / "kept.json"
        self.enterContext(patch("ogstores.kept_steps.RECEIPT", receipt))
        names = ("build", "complete")
        files = {name: paths.record_path(STORE_ID, f"increment-0001-{name}", self.artifacts) for name in names}
        records = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()}
        review = {
            "store_id": STORE_ID, "increment": 1, "accepted_content_sha256": increment.content_sha256(self.change),
            "records": records, "kept_commit": "f" * 40, "splice_commit": later,
            "reviewed": "fixture", "evidence": ["fixture"],
            "confirmed": {"by": "owner", "at": "2027-01-01", "where": "https://github.com/opengwas/opengwasdb-stores/issues/647"},
        }

        def write(*reviews: dict) -> None:
            receipt.write_text(json.dumps({"schema": "ogstores-reviewed-kept-steps-v1", "reviews": list(reviews)}))

        for case, reviews in {
            "none": [], "another Store": [{**review, "store_id": "OGS-00001"}],
            "another Increment": [{**review, "increment": 2}],
            "other accepted content": [{**review, "accepted_content_sha256": "0" * 64}],
            "another engine kept": [{**review, "kept_commit": "a" * 40}],
            "another splice engine": [{**review, "splice_commit": "a" * 40}],
            "Increment 0": [review, {**review, "increment": 0}],
            "the build not kept": [{**review, "records": {k: v for k, v in records.items() if k != "build"}}],
            "a splice kept": [{**review, "records": {**records, "splice": "0" * 64}}],
            "a check kept": [{**review, "records": {**records, "observed-view-check": "0" * 64}}],
            "another completion's record": [{**review, "records": {**records, "complete": "0" * 64}}],
            "an Increment number past four digits": [review, {**review, "increment": 10000}],
            "a padded commit": [review, {**review, "kept_commit": f" {'f' * 40}"}],
            "unconfirmed": [{**review, "confirmed": None}],
            "one bad review beside it": [review, {**review, "evidence": []}],
        }.items():
            with self.subTest(case=case):
                write(*reviews)
                with self.assertRaisesRegex(IncrementExecutionRefused, "Nothing was run, moved or deleted"):
                    self.stage()
                self.assertEqual(self.calls(), built)
        write(review)
        text = receipt.read_text()
        receipt.write_text(text.replace('"reviews"', '"reviews": [7], "reviews"', 1))
        with self.assertRaisesRegex(IncrementExecutionRefused, "repeats a key"):
            self.stage()
        # A record altered since the review is not the one it kept, whatever it still says.
        kept = files["complete"].read_bytes()
        files["complete"].write_bytes(kept + b"\n")
        receipt.write_text(text)
        with self.assertRaisesRegex(IncrementExecutionRefused, "Nothing was run, moved or deleted"):
            self.stage()
        files["complete"].write_bytes(kept)
        self.assertEqual(self.calls(), built)
        staged = self.stage()
        self.assertEqual(self.calls(), [*built, "splice-release"])
        self.assertEqual([record.opengwasdb_rev for record in staged.records], ["f" * 40] * 2 + [later] * 2)
        self.check_publication_gate(staged)
        write()
        with self.assertRaisesRegex(Exception, "did not run under the splice engine"):
            self.check_publication_gate(staged)

    def test_a_stage_killed_as_each_step_starts_runs_that_step_again(self) -> None:
        """Killed after a step's start record and before its engine: the next run starts the step (#647).

        The moments the workflow spec's table lists between a start record and a checkpoint, and
        the check and the splice's plan, which keep none.
        """
        # The engine never started the killed step, and every step before it is reused.
        for step in ("build", "complete", "observed-view-check", "splice-plan", "splice"):
            with self.subTest(step=step):
                case = type(self)("test_a_stage_killed_as_each_step_starts_runs_that_step_again")
                case.setUp()
                try:
                    child = get_context("fork").Process(target=case.stage)
                    with patch.dict(os.environ, {run.KILL_AT_ENV: f"increment-0001-{step}-started"}):
                        child.start()
                    child.join(30)
                    self.assertEqual(child.exitcode, 137)
                    receipt = case.stage()
                    self.assertEqual(receipt.status, "passed")
                    self.assertEqual(case.calls(), ["build-hybrid", "complete-hybrid", "splice-release"])
                    case.check_publication_gate(receipt)
                finally:
                    case.doCleanups()

    def test_a_stage_killed_between_the_two_manifest_files_is_reset_by_start_afresh(self) -> None:
        from ogstores import manifest

        write = manifest._write_text_atomically
        written = []

        def die_on_the_second(text, path):
            if Path(path).parent.name == "0001":  # the Increment's pair, not a check's own temporary copy
                if written:
                    os._exit(137)
                written.append(path)
            write(text, path)

        def staged_until_killed():
            with patch.object(manifest, "_write_text_atomically", side_effect=die_on_the_second):
                self.stage()

        child = get_context("fork").Process(target=staged_until_killed)
        child.start()
        child.join(30)
        self.assertEqual(child.exitcode, 137)
        work = paths.work_dir(STORE_ID, self.artifacts) / "increments" / "0001"
        self.assertEqual([p.name for p in work.iterdir() if p.name.startswith("analyses")], ["analyses.exclusions.json"])
        with self.assertRaisesRegex(IncrementExecutionRefused, "only one of them was written.*--start-afresh"):
            self.stage()
        self.start_afresh()
        self.assertEqual(self.stage().status, "passed")
        self.assertEqual(len(list(work.glob("analyses.exclusions.json.set-aside-*"))), 1)

    def test_another_runs_or_a_damaged_start_record_refuses_and_moves_nothing(self) -> None:
        from ogstores.increment_execution import increment_start_path

        self.kill_at("build-hybrid", "staged")
        start = increment_start_path(STORE_ID, 1, self.artifacts, "build")
        recorded = start.read_text(encoding="utf-8")
        for written, expected in (
            (json.dumps({**json.loads(recorded), "accepted_content_sha256": "0" * 64}), "accepted content"),
            (json.dumps({**json.loads(recorded), "planned_argv": ["opengwasdb", "build-hybrid"]}), "another plan"),
            ("{not json", "cannot be read"),
            (None, "no record of starting it"),
        ):
            with self.subTest(expected=expected):
                if written is None:
                    start.unlink()
                else:
                    start.write_text(written, encoding="utf-8")
                with self.assertRaises(IncrementExecutionRefused) as refused:
                    self.stage()
                self.assertIn(expected, str(refused.exception))
                self.assertIn("--start-afresh", str(refused.exception))
                self.assertTrue((self.checkpoint / "staged").is_dir())
        self.assertEqual(self.calls(), ["build-hybrid"])


if __name__ == "__main__":
    unittest.main()
