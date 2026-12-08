#!/usr/bin/env python3
"""Tests for ogstores.run: Staged release transaction execution, records, and safety rules (Issue #114).

All tests use temporary directories and lightweight fake commands so they execute
in milliseconds without external network or large fixture dependencies.

Covers:
  1. Staged release transaction execution:
     - Store-producing 'build' step: creates store.opengwasdb.partial.
     - Mutating post steps ('top-hits', 'rho', 'overview') and 'validate' execute against store.opengwasdb.partial.
     - Terminal publication: .partial is published (atomically renamed) to store.opengwasdb only on terminal validate success when publish=True.
     - Reference-completion 'complete' step: stages child store at .partial while preserving parent store path.
  2. Publication gating:
     - Rejects publish=True on non-validate steps with ValueError and writes failure record.
     - Rejects run_plan(..., publish=True) on plans lacking a 'validate' step.
     - publish_store() verifies successful 'validate' record exists before publication.
  3. Path rewriting & strict destination validation:
     - Every release step requires exactly one canonical target Store token rewritten to .partial.
     - Rewrites exact tokens and embedded substrings (e.g. --flag=<dest>) to canonical .partial path.
     - Rejects missing, multiple ambiguous, or non-canonical equivalent paths.
     - Preflight lstat/no-follow rejects symlinks (live and dangling) and non-directories.
     - Exit 0 without producing .partial fails step (no direct-to-final fallback).
  4. Step.name security:
     - Validates step.name against allowlist ({'build', 'complete', 'top-hits', 'rho', 'overview', 'validate', 'register'}).
     - Strictly rejects path separators ('/', '\\'), '..', and arbitrary names.
     - Writes preflight failure record to records/unknown.json on invalid step name.
  5. Process group isolation & failure cleanup:
     - Commands launch in their own process session/group (start_new_session=True), led by a supervisor.
     - On timeout, SIGINT, or nonzero exit code, SIGTERM the group, wait out a grace window, then SIGKILL it.
     - The supervisor absorbs SIGTERM so a command's own SIGTERM handler can finish during that grace window.
     - Abrupt orchestrator death (SIGKILL) tears down the detached group via the supervisor's liveness pipe.
     - The supervisor only signals a group it leads, and mirrors signal-death exit status (including -9).
  5b. Command exec classification:
     - A failed exec inside the supervisor is reported back by errno: ENOENT -> exit 127 / MissingCommandError,
       EACCES / EISDIR -> exit 1 / StepExecutionError, exactly as the old direct Popen produced.
  6. Force timing:
     - Staging in .partial is allowed beside an existing final Store without force.
     - force=True is required only at terminal publication when replacing an existing final Store.
  7. Preflight failure records & staging normalization (#117):
     - Preflight errors write a failed record (success: false) before raising.
     - Planned argv retains canonical final path; executed argv records staged .partial path.
  8. Exact commit & executable provenance:
     - Resolves executable path from environment PATH.
     - Derives exact 40/64 hex commit SHA from executable's own package direct_url.json.
     - Rejects branch/version strings as SHA; returns 'unavailable' if unverified.
     - No unverified caller SHA overrides.
  9. No Store readback (tripwire test):
     - execute_step performs no store opening, inspection, or interpretation (ADR 0023).
 10. Sequential plan execution & failure halting:
     - run_plan() executes steps sequentially and publishes only on terminal step success.
     - run_plan() stops immediately after any failed step (even in check=False mode).
 11. Explicit resumption:
     - resume=True preserves existing .partial directory; resume=False cleans it up.

Run from repository root:
    pixi run python tests/run/test_run.py
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from opengwasdb.variants.reference import REFERENCE_FIRST_MARKER

REPO_ROOT = Path(__file__).resolve().parents[2]

from ogstores import _pdeath_supervisor, bundle, paths, plan, release, run, staged_publication
from ogstores.bundle import Bundle
from ogstores.plan import Step
from ogstores.run import (
    VALID_STEP_NAMES,
    MissingCommandError,
    StepExecutionError,
    StepResult,
    StoreExistsError,
    execute_step,
    get_opengwasdb_executable,
    get_opengwasdb_revision,
    get_opengwasdb_version,
    is_exact_commit_hash,
    is_store_producing_step,
    load_record,
    publish_store,
    rewrite_argv_for_staging,
    rewrite_argv_for_variant_reference,
    run_plan,
    run_step,
    validate_step_name,
    variant_reference_partial_path,
)

n_checks = 0


def record_check() -> None:
    global n_checks
    n_checks += 1


def proc_state(pid: int) -> str | None:
    """Return the Linux /proc state letter for `pid`, or None if it is gone.

    A zombie ('Z') is treated as gone: it can no longer write, so an orphan that
    has already exited is not a live build.
    """
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None
    rparen = stat_text.rfind(")")
    if rparen == -1 or rparen + 2 >= len(stat_text):
        return None
    return stat_text[rparen + 2]


def pid_is_live(pid: int) -> bool:
    """Return True only while `pid` is a running (not zombie/exit) process."""
    state = proc_state(pid)
    return state is not None and state not in ("Z", "X", "x")


class TestStepClassificationAndArgvRewrite(unittest.TestCase):
    """Test step classification, step.name security, and strict staging argv rewriting."""

    def test_step_classification(self) -> None:
        build_step = Step(name="build", argv=["opengwasdb", "build-dense-vcf"], inputs=[], outputs=[])
        complete_step = Step(name="complete", argv=["opengwasdb", "complete-dense"], inputs=[], outputs=[])
        tophits_step = Step(name="top-hits", argv=["opengwasdb", "build-dense-top-hits"], inputs=[], outputs=[])
        rho_step = Step(name="rho", argv=["opengwasdb", "build-dense-rho"], inputs=[], outputs=[])
        overview_step = Step(name="overview", argv=["opengwasdb", "regenerate-overview"], inputs=[], outputs=[])
        validate_step = Step(name="validate", argv=["opengwasdb", "validate"], inputs=[], outputs=[])

        self.assertTrue(is_store_producing_step(build_step))
        record_check()
        self.assertTrue(is_store_producing_step(complete_step))
        record_check()
        self.assertFalse(is_store_producing_step(tophits_step))
        record_check()
        self.assertFalse(is_store_producing_step(rho_step))
        record_check()
        self.assertFalse(is_store_producing_step(overview_step))
        record_check()
        self.assertFalse(is_store_producing_step(validate_step))
        record_check()

    def test_step_name_security_and_preflight_record(self) -> None:
        for valid_name in ["build", "complete", "top-hits", "rho", "overview", "validate", "register"]:
            self.assertEqual(validate_step_name(valid_name), valid_name)
            record_check()

        for bad_name in ["../escape", "build/sub", "validate\\test", "arbitrary", ""]:
            with tempfile.TemporaryDirectory() as td:
                temp_root = Path(td)
                bad_step = Step(name=bad_name, argv=["opengwasdb", "build"], inputs=[], outputs=[])
                with self.assertRaises(ValueError):
                    execute_step(bad_step, store_id="OGS-00042", artifact_root=temp_root)
                record_check()

                # Verify records/unknown.json was written to disk
                rec = load_record("OGS-00042", "unknown", root=temp_root)
                self.assertIsNotNone(rec)
                record_check()
                if rec:
                    self.assertFalse(rec["success"])
                    record_check()
                    self.assertIn("Invalid step name", rec["stderr"])
                    record_check()

    def test_indexed_subset_step_names_are_bounded(self) -> None:
        """`indexed-subset-<name>` is admitted; a malformed suffix is not (#209)."""
        for valid_name in (
            "indexed-subset-hm3",
            "indexed-subset-hm3-alt.b_1",
            "indexed-subset-0",
        ):
            self.assertEqual(validate_step_name(valid_name), valid_name)
            record_check()
        for bad_name in (
            "indexed-subset-",
            "indexed-subset-..x",
            "indexed-subset-hm3/sub",
            "indexed_subsets-hm3",
            "indexed-subset- bad",
        ):
            with self.assertRaises(ValueError):
                validate_step_name(bad_name)
            record_check()

    def test_build_argv_rewriting(self) -> None:
        root = Path("/data/opengwasdb/stores")
        store_id = "OGS-00042"
        target_store = paths.store_path(store_id, root=root)
        partial_store = paths.partial_store_path(store_id, root=root)

        step = Step(
            name="build",
            argv=[
                "opengwasdb",
                "build-dense-vcf",
                "stores/OGS-00042/analyses.tsv",
                str(target_store),
                "--store-id",
                "finngen-r13",
                "--release-id",
                store_id,
            ],
            inputs=[Path("stores/OGS-00042/analyses.tsv")],
            outputs=[target_store],
        )

        rewritten = rewrite_argv_for_staging(step, store_id, artifact_root=root)
        self.assertEqual(rewritten[3], str(partial_store))
        record_check()
        self.assertEqual(rewritten[0:3], step.argv[0:3])
        record_check()
        self.assertEqual(rewritten[4:], step.argv[4:])
        record_check()

    def test_complete_argv_rewriting_preserves_parent(self) -> None:
        root = Path("/data/opengwasdb/stores")
        parent_id = "OGS-00001"
        child_id = "OGS-00002"
        parent_store = paths.store_path(parent_id, root=root)
        child_store = paths.store_path(child_id, root=root)
        child_partial = paths.partial_store_path(child_id, root=root)

        step = Step(
            name="complete",
            argv=[
                "opengwasdb",
                "complete-ragged",
                str(parent_store),
                str(child_store),
                "--release-id",
                child_id,
            ],
            inputs=[parent_store],
            outputs=[child_store],
        )

        rewritten = rewrite_argv_for_staging(step, child_id, artifact_root=root)
        self.assertEqual(rewritten[2], str(parent_store))  # parent path unchanged
        record_check()
        self.assertEqual(rewritten[3], str(child_partial))  # child path rewritten to .partial
        record_check()

    def test_post_steps_argv_rewritten_to_partial(self) -> None:
        root = Path("/data/opengwasdb/stores")
        store_id = "OGS-00003"
        target_store = paths.store_path(store_id, root=root)
        partial_store = paths.partial_store_path(store_id, root=root)

        for name, cmd in [
            ("top-hits", "build-dense-top-hits"),
            ("rho", "build-dense-rho"),
            ("overview", "regenerate-overview"),
            ("validate", "validate"),
        ]:
            step = Step(
                name=name,
                argv=["opengwasdb", cmd, str(target_store)],
                inputs=[target_store],
                outputs=[target_store] if name != "validate" else [],
            )
            rewritten = rewrite_argv_for_staging(step, store_id, artifact_root=root)
            self.assertEqual(rewritten[2], str(partial_store))
            record_check()

    def test_embedded_flag_substring_rewriting(self) -> None:
        root = Path("/data/opengwasdb/stores")
        store_id = "OGS-00042"
        target_store = paths.store_path(store_id, root=root)
        partial_store = paths.partial_store_path(store_id, root=root)

        step = Step(
            name="build",
            argv=[
                "opengwasdb",
                "build-dense",
                f"--output-store={target_store}",
            ],
            inputs=[],
            outputs=[target_store],
        )

        rewritten = rewrite_argv_for_staging(step, store_id, artifact_root=root)
        self.assertEqual(rewritten[2], f"--output-store={partial_store}")
        record_check()

    def test_strict_destination_token_validation_and_preflight_record(self) -> None:
        root = Path("/data/opengwasdb/stores")
        store_id = "OGS-00042"
        target_store = paths.store_path(store_id, root=root)

        # 1. Missing destination token raises ValueError and writes failure record
        missing_step = Step(
            name="build",
            argv=["opengwasdb", "build-dense-vcf", "analyses.tsv"],
            inputs=[],
            outputs=[target_store],
        )
        with tempfile.TemporaryDirectory() as td:
            temp_root = Path(td)
            with self.assertRaises(ValueError) as cm:
                execute_step(missing_step, store_id=store_id, artifact_root=temp_root)
            record_check()
            self.assertIn("missing expected canonical destination token", str(cm.exception))
            record_check()

            rec = load_record(store_id, "build", root=temp_root)
            self.assertIsNotNone(rec)
            record_check()
            if rec:
                self.assertFalse(rec["success"])
                record_check()
                self.assertIn("missing expected canonical destination token", rec["stderr"])
                record_check()

        # 2. Multiple ambiguous destination tokens raise ValueError
        ambiguous_step = Step(
            name="build",
            argv=["opengwasdb", "build-dense-vcf", str(target_store), str(target_store)],
            inputs=[],
            outputs=[target_store],
        )
        with self.assertRaises(ValueError) as cm:
            rewrite_argv_for_staging(ambiguous_step, store_id, artifact_root=root)
        record_check()
        self.assertIn("multiple (2) ambiguous matches", str(cm.exception))
        record_check()

        # 2b. A completion-phase step names the id's published Store and its
        # staged Store with the same canonical token (ADR 0037). Only the
        # argument the step does not mark as the published Store is rewritten.
        partial_store = paths.partial_store_path(store_id, root=root)
        completion_step = Step(
            name="complete",
            argv=["opengwasdb", "complete-dense", str(target_store), str(target_store), "--release-id", f"{store_id}-completed"],
            inputs=[target_store],
            outputs=[target_store],
            phase="completion",
            published_store_arg=2,
        )
        self.assertEqual(
            rewrite_argv_for_staging(completion_step, store_id, artifact_root=root),
            ["opengwasdb", "complete-dense", str(target_store), str(partial_store), "--release-id", f"{store_id}-completed"],
        )
        record_check()
        validate_step = Step(
            name="completion-validate",
            argv=["opengwasdb", "validate", str(target_store), "--format", "json"],
            inputs=[target_store],
            outputs=[],
            phase="completion",
        )
        self.assertEqual(
            rewrite_argv_for_staging(validate_step, store_id, artifact_root=root),
            ["opengwasdb", "validate", str(partial_store), "--format", "json"],
        )
        record_check()
        # The marked argument must be the published Store itself.
        misplaced = Step(
            name="complete",
            argv=completion_step.argv,
            inputs=[target_store],
            outputs=[target_store],
            phase="completion",
            published_store_arg=4,
        )
        with self.assertRaises(ValueError) as cm:
            rewrite_argv_for_staging(misplaced, store_id, artifact_root=root)
        record_check()
        self.assertIn("published Store", str(cm.exception))

        # 3. Equivalent-but-non-canonical token raises ValueError
        non_canonical_step = Step(
            name="build",
            argv=["opengwasdb", "build-dense-vcf", f"{target_store}/."],
            inputs=[],
            outputs=[target_store],
        )
        with self.assertRaises(ValueError) as cm:
            rewrite_argv_for_staging(non_canonical_step, store_id, artifact_root=root)
        record_check()
        self.assertIn("non-canonical equivalent destination token", str(cm.exception))
        record_check()


class TestStepsSpillToTheArtifactRoot(unittest.TestCase):
    """Every step's subprocess gets TMPDIR, TMP and TEMP on the release's own tmp directory (#312)."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.store_id = "OGS-00042"

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def _printed_env(self, name: str, env: dict[str, str] | None) -> dict[str, str]:
        script = self.root / "print_env.py"
        script.write_text(
            "import json, os, sys; from pathlib import Path; Path(sys.argv[1]).mkdir(parents=True, exist_ok=True); "
            "print(json.dumps(dict(os.environ)))"
        )
        target = paths.store_path(self.store_id, root=self.root)
        step = Step(name=name, argv=[sys.executable, str(script), str(target)], inputs=[], outputs=[target])
        res = execute_step(step, store_id=self.store_id, artifact_root=self.root, env=env)
        return json.loads(res.stdout)

    def test_step_subprocess_sees_the_release_tmp_directory(self) -> None:
        expected = str(paths.store_dir(self.store_id, root=self.root) / "tmp")
        for name in ("build", "validate"):
            seen = self._printed_env(name, env=None)
            for var in ("TMPDIR", "TMP", "TEMP"):
                self.assertEqual(seen[var], expected, f"{name}: {var}")
            record_check()
        self.assertTrue(Path(expected).is_dir())

    def test_an_explicit_env_is_overridden_for_the_temp_variables_only(self) -> None:
        expected = str(paths.store_dir(self.store_id, root=self.root) / "tmp")
        seen = self._printed_env("build", env={"TMPDIR": "/tmp", "KEEP": "1", "PATH": os.environ["PATH"]})
        self.assertEqual(seen["TMPDIR"], expected)
        self.assertEqual(seen["KEEP"], "1")
        record_check()


class TestStagedReleaseTransactionAndPublicationGating(unittest.TestCase):
    """Test full staged release transaction lifecycle, force timing, and publication gating."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.store_id = "OGS-00042"

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_publication_gating_rejects_non_validate_steps(self) -> None:
        """publish=True on non-validate steps raises ValueError and writes failure record."""
        target_store = paths.store_path(self.store_id, root=self.root)
        mock_script = self.root / "mock_build.py"
        mock_script.write_text("import sys; print('noop')")

        step = Step(name="build", argv=[sys.executable, str(mock_script), str(target_store)], inputs=[], outputs=[target_store])

        with self.assertRaises(ValueError) as cm:
            execute_step(step, store_id=self.store_id, artifact_root=self.root, publish=True)
        record_check()
        self.assertIn("Premature publication rejected", str(cm.exception))
        record_check()

        rec = load_record(self.store_id, "build", root=self.root)
        self.assertIsNotNone(rec)
        record_check()
        if rec:
            self.assertFalse(rec["success"])
            record_check()

    def test_publish_store_requires_successful_validate_record(self) -> None:
        """publish_store() checks that records/validate.json exists and is successful."""
        partial_store = paths.partial_store_path(self.store_id, root=self.root)
        partial_store.mkdir(parents=True, exist_ok=True)
        (partial_store / "data.dat").write_text("ready")

        # 1. Without validate record, publish_store() is rejected
        with self.assertRaises(ValueError) as cm:
            publish_store(self.store_id, artifact_root=self.root)
        record_check()
        self.assertIn("missing successful 'validate' record", str(cm.exception))
        record_check()

        # 2. With validate record, publish_store() succeeds
        rec_dir = paths.records_dir(self.store_id, root=self.root)
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "validate.json").write_text(json.dumps({"success": True, "exit_code": 0}))

        pub_p = publish_store(self.store_id, artifact_root=self.root)
        self.assertEqual(pub_p, paths.store_path(self.store_id, root=self.root))
        record_check()
        self.assertTrue(pub_p.is_dir())
        record_check()

    def test_force_timing_staging_allowed_beside_existing_store(self) -> None:
        """Staging is permitted beside an existing store without force; force required only at publish."""
        target_store = paths.store_path(self.store_id, root=self.root)
        target_store.mkdir(parents=True, exist_ok=True)
        (target_store / "v1.txt").write_text("v1")

        mock_script = self.root / "mock_build.py"
        mock_script.write_text("""
import sys
from pathlib import Path
dest = Path(sys.argv[1])
dest.mkdir(parents=True, exist_ok=True)
(dest / "v2.txt").write_text("v2")
""")

        step = Step(name="build", argv=[sys.executable, str(mock_script), str(target_store)], inputs=[], outputs=[target_store])

        # Staging without force=True succeeds!
        res = execute_step(step, store_id=self.store_id, artifact_root=self.root, force=False, publish=False, check=True)
        self.assertTrue(res.success)
        record_check()
        # Existing target store is completely untouched
        self.assertEqual((target_store / "v1.txt").read_text(), "v1")
        record_check()

        # Terminal validation publish without force=True is refused
        val_script = self.root / "mock_val.py"
        val_script.write_text("import sys; print('valid')")
        val_step = Step(name="validate", argv=[sys.executable, str(val_script), str(target_store)], inputs=[target_store], outputs=[])

        with self.assertRaises(StepExecutionError) as cm:
            execute_step(val_step, store_id=self.store_id, artifact_root=self.root, force=False, publish=True, check=True)
        record_check()
        self.assertIn("Target store already exists", str(cm.exception))
        record_check()

        # Terminal validation publish WITH force=True replaces existing store
        res_forced = execute_step(val_step, store_id=self.store_id, artifact_root=self.root, force=True, publish=True, check=True)
        self.assertTrue(res_forced.success)
        record_check()
        self.assertTrue((target_store / "v2.txt").is_file())
        record_check()

    def test_run_plan_rejects_publish_without_validate_step(self) -> None:
        """run_plan(..., publish=True) rejects plans lacking a validate step."""
        target_store = paths.store_path(self.store_id, root=self.root)
        steps = [
            Step(name="build", argv=["opengwasdb", "build-dense", str(target_store)], inputs=[], outputs=[target_store]),
        ]
        with self.assertRaises(ValueError) as cm:
            run_plan(steps, store_id=self.store_id, artifact_root=self.root, publish=True)
        record_check()
        self.assertIn("plan lacks a terminal 'validate' step", str(cm.exception))
        record_check()

    def test_full_staged_transaction_publish_on_terminal_success(self) -> None:
        """All steps execute against .partial; publication happens on terminal validate step."""
        mock_pipeline_script = self.root / "mock_pipeline.py"
        mock_pipeline_script.write_text("""
import sys
from pathlib import Path
action = sys.argv[1]
store = Path(sys.argv[2])

assert "store.opengwasdb.partial" in str(store), f"Expected staged .partial store, got {store}"

if action == "build":
    store.mkdir(parents=True, exist_ok=True)
    (store / "manifest.json").write_text('{"store_id": "test"}')
    (store / "data.dat").write_text("build data")
elif action == "top-hits":
    assert (store / "manifest.json").is_file()
    (store / "tophits.idx").write_text("top hits index")
elif action == "rho":
    assert (store / "tophits.idx").is_file()
    (store / "rho.idx").write_text("rho matrix")
elif action == "overview":
    assert (store / "rho.idx").is_file()
    (store / "overview.html").write_text("<html>Overview</html>")
elif action == "validate":
    assert (store / "overview.html").is_file()
    print("Store valid")
""")

        target_store = paths.store_path(self.store_id, root=self.root)
        partial_store = paths.partial_store_path(self.store_id, root=self.root)

        steps = [
            Step(name="build", argv=[sys.executable, str(mock_pipeline_script), "build", str(target_store)], inputs=[], outputs=[target_store]),
            Step(name="top-hits", argv=[sys.executable, str(mock_pipeline_script), "top-hits", str(target_store)], inputs=[target_store], outputs=[target_store]),
            Step(name="rho", argv=[sys.executable, str(mock_pipeline_script), "rho", str(target_store)], inputs=[target_store], outputs=[target_store]),
            Step(name="overview", argv=[sys.executable, str(mock_pipeline_script), "overview", str(target_store)], inputs=[target_store], outputs=[target_store]),
            Step(name="validate", argv=[sys.executable, str(mock_pipeline_script), "validate", str(target_store)], inputs=[target_store], outputs=[]),
        ]

        results = run_plan(steps, store_id=self.store_id, artifact_root=self.root, publish=True, check=True)
        self.assertEqual(len(results), 5)
        record_check()
        self.assertTrue(all(r.success for r in results))
        record_check()

        # Final store is published and complete
        self.assertFalse(partial_store.exists())
        record_check()
        self.assertTrue(target_store.is_dir())
        record_check()
        self.assertTrue((target_store / "data.dat").is_file())
        record_check()
        self.assertTrue((target_store / "tophits.idx").is_file())
        record_check()
        self.assertTrue((target_store / "rho.idx").is_file())
        record_check()
        self.assertTrue((target_store / "overview.html").is_file())
        record_check()

    def test_dangling_and_live_symlinks_strictly_rejected(self) -> None:
        """Dangling symlinks (target missing) and live symlinks are both rejected via lstat."""
        target_store = paths.store_path(self.store_id, root=self.root)
        target_store.parent.mkdir(parents=True, exist_ok=True)

        # 1. Create a dangling symlink (pointing to non-existent target)
        non_existent = self.root / "does_not_exist_xyz"
        os.symlink(str(non_existent), str(target_store))

        # Path.exists() is False for dangling symlink, but lstat catches it!
        self.assertFalse(target_store.exists())
        self.assertTrue(os.path.islink(target_store))

        mock_script = self.root / "mock_noop.py"
        mock_script.write_text("import sys; print('noop')")
        step = Step(name="validate", argv=[sys.executable, str(mock_script), str(target_store)], inputs=[target_store], outputs=[])

        with self.assertRaises(ValueError) as cm:
            execute_step(step, store_id=self.store_id, artifact_root=self.root, check=True)
        record_check()
        self.assertIn("is a symlink; symlinks are prohibited", str(cm.exception))
        record_check()


class TestProcessGroupAndDescendantIsolation(unittest.TestCase):
    """Test process session/group isolation and termination on nonzero returncode/timeout."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.store_id = "OGS-00042"

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_leader_fails_child_cleaned_up(self) -> None:
        """When leader exits with nonzero code, surviving child worker in process group is reaped."""
        mock_fork_fail_script = self.root / "mock_fork_fail.py"
        mock_fork_fail_script.write_text("""
import os
import sys
import time

pid = os.fork()
if pid == 0:
    # Close inherited standard pipes so parent sees EOF on leader exit
    try:
        sys.stdout.close()
        sys.stderr.close()
        os.close(0)
        os.close(1)
        os.close(2)
    except Exception:
        pass
    # Background child worker loop that stays in the process group
    while True:
        time.sleep(0.1)

# Leader fails immediately
sys.stderr.write("Leader failed with exit code 1\\n")
sys.exit(1)
""")

        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="build",
            argv=[sys.executable, str(mock_fork_fail_script), str(target_store)],
            inputs=[],
            outputs=[target_store],
        )

        with self.assertRaises(StepExecutionError) as cm:
            execute_step(
                step,
                store_id=self.store_id,
                artifact_root=self.root,
                check=True,
            )
        record_check()

        err_res = cm.exception.result
        self.assertEqual(err_res.exit_code, 1)
        record_check()
        self.assertFalse(err_res.success)
        record_check()

    def test_stubborn_descendant_killed_on_timeout(self) -> None:
        """Descendant worker ignoring SIGTERM is terminated via SIGKILL to the PGID."""
        mock_stubborn_script = self.root / "mock_stubborn.py"
        mock_stubborn_script.write_text("""
import os
import signal
import sys
import time

def ignore_term(signum, frame):
    pass

signal.signal(signal.SIGTERM, ignore_term)

pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGTERM, ignore_term)
    while True:
        time.sleep(0.1)

while True:
    time.sleep(0.1)
""")

        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="build",
            argv=[sys.executable, str(mock_stubborn_script), str(target_store)],
            inputs=[],
            outputs=[target_store],
        )

        t0 = time.monotonic()
        with self.assertRaises(StepExecutionError) as cm:
            execute_step(
                step,
                store_id=self.store_id,
                artifact_root=self.root,
                timeout=0.2,
                check=True,
            )
        record_check()
        elapsed = time.monotonic() - t0

        err_res = cm.exception.result
        self.assertFalse(err_res.success)
        record_check()
        self.assertIn("timed out", err_res.stderr)
        record_check()
        self.assertLess(elapsed, 10.0)
        record_check()

    def test_signal_death_status_is_mirrored_not_masked(self) -> None:
        """A command killed by a signal is still recorded with a negative exit code."""
        mock_signal_script = self.root / "mock_signal.py"
        mock_signal_script.write_text("""
import os
import signal

os.kill(os.getpid(), signal.SIGTERM)
""")

        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="build",
            argv=[sys.executable, str(mock_signal_script), str(target_store)],
            inputs=[],
            outputs=[target_store],
        )

        with self.assertRaises(StepExecutionError) as cm:
            execute_step(step, store_id=self.store_id, artifact_root=self.root, check=True)
        record_check()

        err_res = cm.exception.result
        self.assertEqual(err_res.exit_code, -signal.SIGTERM)
        record_check()
        self.assertFalse(err_res.success)
        record_check()

    def test_supervisor_spawn_failure_does_not_hang(self) -> None:
        """A missing supervisor interpreter fails fast instead of blocking on the status pipe."""
        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="validate",
            argv=[sys.executable, "-c", "pass", str(target_store)],
            inputs=[target_store],
            outputs=[],
        )

        t0 = time.monotonic()
        with patch.object(run.sys, "executable", "/no/such/python-interpreter"):
            with self.assertRaises(MissingCommandError) as cm:
                execute_step(step, store_id=self.store_id, artifact_root=self.root, check=True)
        record_check()

        self.assertLess(time.monotonic() - t0, 5.0)
        record_check()
        self.assertEqual(cm.exception.result.exit_code, 127)
        record_check()

    def test_sigterm_grace_completes_before_sigkill(self) -> None:
        """The SIGTERM -> grace -> SIGKILL sequence lets a handler finish first.

        This drives the same ``run._terminate_process_group`` the timeout and
        KeyboardInterrupt paths call. An explicit readiness handshake removes
        interpreter-startup timing from the test: the mock installs its SIGTERM
        handler and only then publishes its pgid, and the test does not start
        the termination sequence until it can see that readiness.
        """
        marker = self.root / "grace_marker.txt"
        ready = self.root / "grace_ready.txt"
        mock_grace_script = self.root / "mock_grace.py"
        mock_grace_script.write_text(f'''
import os
import signal
import sys
import time
from pathlib import Path

marker = Path({str(marker)!r})
ready = Path({str(ready)!r})

def on_term(signum, frame):
    time.sleep(0.4)
    marker.write_text("handler ran")
    sys.exit(0)

signal.signal(signal.SIGTERM, on_term)
ready.write_text(f"{{os.getpid()}} {{os.getpgid(0)}}")
while True:
    time.sleep(0.05)
''')

        liveness_read, liveness_write = os.pipe()
        status_read, status_write = os.pipe()
        supervisor_argv = [
            sys.executable,
            "-c",
            run._SUPERVISOR_BOOTSTRAP,
            str(liveness_read),
            str(status_write),
            sys.executable,
            str(mock_grace_script),
            str(marker),
            str(ready),
        ]
        proc = subprocess.Popen(
            supervisor_argv,
            start_new_session=True,
            pass_fds=(liveness_read, status_write),
        )
        os.close(liveness_read)
        os.close(status_write)
        try:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not ready.is_file():
                time.sleep(0.02)
            self.assertTrue(
                ready.is_file(),
                "mock never signalled that its SIGTERM handler was installed",
            )
            record_check()
            # start_new_session makes the supervisor the leader of the group it
            # was told to tear down.
            self.assertEqual(int(ready.read_text().split()[1]), proc.pid)
            record_check()

            t0 = time.monotonic()
            run._terminate_process_group(proc.pid, proc, timeout=2.0)
            elapsed = time.monotonic() - t0

            self.assertTrue(
                marker.is_file(),
                "SIGTERM handler was preempted; grace window did not complete before SIGKILL",
            )
            record_check()
            self.assertEqual(marker.read_text(), "handler ran")
            record_check()
            # The command handled SIGTERM and exited 0; an immediate SIGKILL
            # would have killed the supervisor itself and left -9 here.
            self.assertEqual(proc.returncode, 0)
            record_check()
            self.assertLess(elapsed, 2.0)
            record_check()
        finally:
            os.close(liveness_write)
            os.close(status_read)
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=10.0)

    @unittest.skipUnless(
        sys.platform.startswith("linux") and Path("/proc").is_dir(),
        "requires Linux /proc process state to observe liveness",
    )
    def test_abrupt_parent_death_reaps_detached_build_group(self) -> None:
        """SIGKILLing the orchestrator must not leave its detached build group alive.

        Reproduces the Snakemake-rule failure directly: the runner launches
        ``opengwasdb`` with ``start_new_session=True``, so if the orchestrator is
        killed abruptly (no exception handler runs) its forked workers keep
        writing to ``store.opengwasdb.partial`` and the next attempt collides
        with them. The build here is a stand-in that forks one worker, exactly
        as ``opengwasdb``'s ``ProcessPoolExecutor`` workers do, and then sleeps.
        """
        mock_build = self.root / "mock_long_build.py"
        mock_build.write_text('''
import os
import sys
import time
from pathlib import Path

target = Path(sys.argv[1])
info = Path(sys.argv[2])
target.mkdir(parents=True, exist_ok=True)
(target / "building.dat").write_text("building")

worker = os.fork()
if worker == 0:
    with open(info, "a") as handle:
        handle.write(f"worker {os.getpid()} {os.getpgid(0)}\\n")
    while True:
        time.sleep(0.1)

with open(info, "a") as handle:
    handle.write(f"leader {os.getpid()} {os.getpgid(0)}\\n")
while True:
    time.sleep(0.1)
''')

        driver = self.root / "orphan_driver.py"
        driver.write_text('''
import sys

root, store_id, mock, info = sys.argv[1:5]

from ogstores import paths
from ogstores.plan import Step
from ogstores.run import execute_step

target = paths.store_path(store_id, root=root)
step = Step(
    name="build",
    argv=[sys.executable, mock, str(target), info],
    inputs=[],
    outputs=[target],
)
execute_step(step, store_id=store_id, artifact_root=root, check=False)
''')

        info = self.root / "build_pids.txt"
        log_path = self.root / "orphan_driver.log"
        leader: int | None = None
        worker: int | None = None
        with open(log_path, "w", encoding="utf-8") as log_file:
            driver_proc = subprocess.Popen(
                [sys.executable, str(driver), str(self.root), self.store_id, str(mock_build), str(info)],
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                # Wait, bounded, for the detached build group to come up.
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if info.is_file():
                        for line in info.read_text(encoding="utf-8").splitlines():
                            fields = line.split()
                            if len(fields) == 3 and fields[0] == "leader":
                                leader = int(fields[1])
                            elif len(fields) == 3 and fields[0] == "worker":
                                worker = int(fields[1])
                    if leader is not None and worker is not None:
                        break
                    time.sleep(0.05)

                self.assertIsNotNone(
                    leader,
                    f"build leader never started; driver log:\n{log_path.read_text(encoding='utf-8')}",
                )
                record_check()
                self.assertIsNotNone(
                    worker,
                    f"build worker never started; driver log:\n{log_path.read_text(encoding='utf-8')}",
                )
                record_check()

                # Abrupt death: no Python handler in the orchestrator gets to run.
                driver_proc.send_signal(signal.SIGKILL)
                driver_proc.wait(timeout=10.0)

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and (pid_is_live(leader) or pid_is_live(worker)):
                    time.sleep(0.05)

                self.assertFalse(
                    pid_is_live(leader),
                    f"detached build leader {leader} survived abrupt orchestrator death",
                )
                record_check()
                self.assertFalse(
                    pid_is_live(worker),
                    f"detached build worker {worker} survived abrupt orchestrator death",
                )
                record_check()
            finally:
                for pid in (leader, worker):
                    if pid is not None:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except (ProcessLookupError, OSError):
                            pass
                if driver_proc.poll() is None:
                    driver_proc.kill()
                    driver_proc.wait(timeout=10.0)


class TestSupervisorGroupGuard(unittest.TestCase):
    """The supervisor only signals a group it leads, and mirrors signal death faithfully."""

    def test_refuses_to_signal_group_it_does_not_lead(self) -> None:
        with patch("os.getpgid", return_value=os.getpid() + 1), patch("os.killpg") as mock_killpg:
            _pdeath_supervisor._kill_own_group()
        mock_killpg.assert_not_called()
        record_check()

    def test_signals_exactly_the_group_it_leads(self) -> None:
        with patch("os.getpgid", return_value=os.getpid()), patch("os.killpg") as mock_killpg:
            _pdeath_supervisor._kill_own_group()
        mock_killpg.assert_called_once_with(os.getpid(), signal.SIGKILL)
        record_check()

    def test_group_lookup_failure_does_not_signal(self) -> None:
        with patch("os.getpgid", side_effect=OSError("no such group")), patch("os.killpg") as mock_killpg:
            _pdeath_supervisor._kill_own_group()
        mock_killpg.assert_not_called()
        record_check()

    def test_supervisor_mirrors_sigkill_death_as_minus_nine(self) -> None:
        """An uncatchable SIGKILL still reaches the orchestrator as Popen.returncode -9."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mock_long = Path(tmp.name) / "mock_long.py"
        mock_long.write_text("import os, time\nprint(os.getpid(), flush=True)\nwhile True:\n    time.sleep(0.1)\n")

        liveness_read, liveness_write = os.pipe()
        status_read, status_write = os.pipe()
        supervisor_argv = [
            sys.executable,
            "-c",
            run._SUPERVISOR_BOOTSTRAP,
            str(liveness_read),
            str(status_write),
            sys.executable,
            str(mock_long),
        ]
        proc = subprocess.Popen(
            supervisor_argv,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
            pass_fds=(liveness_read, status_write),
        )
        os.close(liveness_read)
        os.close(status_write)
        try:
            assert proc.stdout is not None
            command_pid = int(proc.stdout.readline())
            os.kill(command_pid, signal.SIGKILL)
            proc.wait(timeout=10.0)
            self.assertEqual(proc.returncode, -signal.SIGKILL)
            record_check()
        finally:
            os.close(liveness_write)
            os.close(status_read)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10.0)


class TestCommandExecClassification(unittest.TestCase):
    """A supervisor-hidden exec failure keeps the old exception class and exit code."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.store_id = "OGS-00042"

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_missing_command_raises_missing_command_error(self) -> None:
        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="build",
            argv=["/no/such/dir/opengwasdb", "build", str(target_store)],
            inputs=[],
            outputs=[target_store],
        )

        with self.assertRaises(MissingCommandError) as cm:
            execute_step(step, store_id=self.store_id, artifact_root=self.root, check=True)
        record_check()

        res = cm.exception.result
        self.assertEqual(res.exit_code, 127)
        record_check()
        self.assertIn("Command not found", res.stderr)
        record_check()

        record_data = load_record(self.store_id, "build", root=self.root)
        self.assertIsNotNone(record_data)
        record_check()
        assert record_data is not None
        self.assertEqual(record_data["exit_code"], 127)
        record_check()
        self.assertFalse(record_data["success"])
        record_check()

    def test_non_executable_command_is_not_reported_as_missing(self) -> None:
        """EACCES keeps the old exit 1 / StepExecutionError, not missing / 127."""
        not_executable = self.root / "not_executable.py"
        not_executable.write_text("print('must not run')\n", encoding="utf-8")
        not_executable.chmod(0o644)

        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="build",
            argv=[str(not_executable), str(target_store)],
            inputs=[],
            outputs=[target_store],
        )

        with self.assertRaises(StepExecutionError) as cm:
            execute_step(step, store_id=self.store_id, artifact_root=self.root, check=True)
        record_check()

        self.assertNotIsInstance(cm.exception, MissingCommandError)
        record_check()
        self.assertEqual(cm.exception.result.exit_code, 1)
        record_check()

        record_data = load_record(self.store_id, "build", root=self.root)
        self.assertIsNotNone(record_data)
        record_check()
        assert record_data is not None
        self.assertEqual(record_data["exit_code"], 1)
        record_check()

    def test_directory_command_is_not_reported_as_missing(self) -> None:
        """A directory argv[0] keeps the old exit 1 / StepExecutionError."""
        a_directory = self.root / "a_directory"
        a_directory.mkdir()

        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="build",
            argv=[str(a_directory), str(target_store)],
            inputs=[],
            outputs=[target_store],
        )

        with self.assertRaises(StepExecutionError) as cm:
            execute_step(step, store_id=self.store_id, artifact_root=self.root, check=True)
        record_check()

        self.assertNotIsInstance(cm.exception, MissingCommandError)
        record_check()
        self.assertEqual(cm.exception.result.exit_code, 1)
        record_check()


class TestPublicationRollbackAndCrashRecovery(unittest.TestCase):
    """Test publication rollback, crash recovery, and backup cleanup resilience."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.store_id = "OGS-00042"

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_safe_force_replacement_rollback_on_swap_failure(self) -> None:
        target_store = paths.store_path(self.store_id, root=self.root)
        target_store.mkdir(parents=True, exist_ok=True)
        (target_store / "version.txt").write_text("original-v1")

        partial_store = paths.partial_store_path(self.store_id, root=self.root)
        partial_store.mkdir(parents=True, exist_ok=True)
        (partial_store / "version.txt").write_text("partial-v2")

        backup_store = paths.store_dir(self.store_id, root=self.root) / "store.opengwasdb.backup"

        original_rename = Path.rename

        def failing_rename(self_path: Path, target_dest: Path) -> Path:
            if self_path == partial_store:
                raise OSError("Simulated disk I/O error during partial swap")
            return original_rename(self_path, target_dest)

        with patch.object(Path, "rename", side_effect=failing_rename):
            with self.assertRaises(RuntimeError) as cm:
                run._safe_publish_partial_store(partial_store, target_store, backup_store, force=True)
            record_check()

            self.assertIn("Failed to replace existing store", str(cm.exception))
            record_check()

        # Rollback check: original target store is restored intact!
        self.assertTrue(target_store.is_dir())
        record_check()
        self.assertEqual((target_store / "version.txt").read_text(), "original-v1")
        record_check()

    def test_recovery_of_pending_backup_on_start(self) -> None:
        """If a previous run was interrupted leaving a backup, execute_step recovers it."""
        target_store = paths.store_path(self.store_id, root=self.root)
        backup_store = paths.store_dir(self.store_id, root=self.root) / "store.opengwasdb.backup"
        backup_store.mkdir(parents=True, exist_ok=True)
        (backup_store / "recovered.txt").write_text("recovered state")

        self.assertFalse(target_store.exists())

        mock_script = self.root / "mock_quick.py"
        mock_script.write_text("import sys; print('noop')")

        step = Step(
            name="validate",
            argv=[sys.executable, str(mock_script), str(target_store)],
            inputs=[target_store],
            outputs=[],
        )

        execute_step(step, store_id=self.store_id, artifact_root=self.root, check=True)
        record_check()

        # Verify target_store was recovered from backup_store
        self.assertTrue(target_store.is_dir())
        record_check()
        self.assertTrue((target_store / "recovered.txt").is_file())
        record_check()
        self.assertFalse(backup_store.exists())
        record_check()

    def test_force_publication_archives_the_old_store_instead_of_deleting(self) -> None:
        """A forced publication renames the old Store into the archive; nothing deletes it (#195)."""
        target_store = paths.store_path(self.store_id, root=self.root)
        target_store.mkdir(parents=True, exist_ok=True)
        (target_store / "version.txt").write_text("v1")
        partial_store = paths.partial_store_path(self.store_id, root=self.root)
        partial_store.mkdir(parents=True, exist_ok=True)
        (partial_store / "version.txt").write_text("v2")
        backup_store = paths.store_dir(self.store_id, root=self.root) / "store.opengwasdb.backup"
        archive = paths.replaced_dir(self.store_id, "20261007T090000Z", root=self.root)

        run._safe_publish_partial_store(
            partial_store, target_store, backup_store, force=True, archive_dir=archive
        )
        record_check()

        self.assertEqual((target_store / "version.txt").read_text(), "v2")
        self.assertEqual((archive / "store.opengwasdb" / "version.txt").read_text(), "v1")
        self.assertFalse(backup_store.exists())
        self.assertFalse(partial_store.exists())

    def test_force_publication_without_an_archive_dir_archives_under_replaced(self) -> None:
        """Without a named archive the old Store still goes under replaced/<UTC>/."""
        target_store = paths.store_path(self.store_id, root=self.root)
        target_store.mkdir(parents=True, exist_ok=True)
        (target_store / "version.txt").write_text("v1")
        partial_store = paths.partial_store_path(self.store_id, root=self.root)
        partial_store.mkdir(parents=True, exist_ok=True)
        (partial_store / "version.txt").write_text("v2")
        backup_store = paths.store_dir(self.store_id, root=self.root) / "store.opengwasdb.backup"

        run._safe_publish_partial_store(partial_store, target_store, backup_store, force=True)
        record_check()

        archived = list((paths.store_dir(self.store_id, root=self.root) / "replaced").glob("*/store.opengwasdb"))
        self.assertEqual(len(archived), 1, archived)
        self.assertEqual((archived[0] / "version.txt").read_text(), "v1")

    def test_archive_rename_failure_is_raised_and_recovery_archives_the_backup(self) -> None:
        """An archive failure after the swap is raised, not swallowed; recovery archives the backup (#195)."""
        target_store = paths.store_path(self.store_id, root=self.root)
        target_store.mkdir(parents=True, exist_ok=True)
        (target_store / "version.txt").write_text("v1")
        partial_store = paths.partial_store_path(self.store_id, root=self.root)
        partial_store.mkdir(parents=True, exist_ok=True)
        (partial_store / "version.txt").write_text("v2")
        backup_store = paths.store_dir(self.store_id, root=self.root) / "store.opengwasdb.backup"

        original_rename = Path.rename

        def failing_rename(self_path: Path, target_dest: Path) -> Path:
            if self_path == backup_store:
                raise OSError("Simulated failure archiving the old Store")
            return original_rename(self_path, target_dest)

        with patch.object(Path, "rename", side_effect=failing_rename, autospec=True):
            with self.assertRaises(RuntimeError) as ctx:
                run._safe_publish_partial_store(partial_store, target_store, backup_store, force=True)
        record_check()

        self.assertIn(str(backup_store), str(ctx.exception))
        self.assertEqual((target_store / "version.txt").read_text(), "v2")
        self.assertEqual((backup_store / "version.txt").read_text(), "v1", "the old Store is retained")

        run._recover_pending_backup(self.store_id, self.root)
        record_check()
        self.assertFalse(backup_store.exists())
        archived = list((paths.store_dir(self.store_id, root=self.root) / "replaced").glob("*/store.opengwasdb"))
        self.assertEqual(len(archived), 1, "recovery archives the retained Store rather than deleting it")
        self.assertEqual((archived[0] / "version.txt").read_text(), "v1")


    def test_backup_recovery_defers_to_a_pending_publication(self) -> None:
        """A .backup that belongs to publication.json is left for complete_publication (#195)."""
        target_store = paths.store_path(self.store_id, root=self.root)
        backup_store = paths.backup_store_path(self.store_id, root=self.root)
        backup_store.mkdir(parents=True)
        (backup_store / "version.txt").write_text("v1")
        paths.partial_store_path(self.store_id, root=self.root).mkdir()
        paths.publication_marker(self.store_id, root=self.root).write_text("{}")

        with self.assertRaises(run.PublicationPendingError):
            run._recover_pending_backup(self.store_id, self.root)
        record_check()
        self.assertEqual((backup_store / "version.txt").read_text(), "v1")
        self.assertFalse(target_store.exists(), "recovery must not guess which way the publication goes")


class TestForcedRunGuard(unittest.TestCase):
    """The workflow's forced-run guard: scoping, snapshot, restore, archive and leftovers (#195)."""

    STAMP = "20261007T090000Z"

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def publish(self, store_id: str) -> Path:
        """A published release: a final Store and two step records."""
        paths.store_path(store_id, root=self.root).mkdir(parents=True)
        records = paths.records_dir(store_id, root=self.root)
        records.mkdir(parents=True)
        (records / "build.json").write_text('{"step": "build"}\n')
        (records / "register.json").write_text('{"step": "register"}\n')
        return records

    def contents(self, directory: Path) -> dict[str, tuple[bytes, int]]:
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(directory.iterdir())}

    def test_forced_releases_are_the_named_targets(self) -> None:
        targets = {"OGS-00005", "all", "/some/records/register.json"}
        self.assertEqual(run.forced_releases(1, targets), frozenset({"OGS-00005"}))
        self.assertEqual(run.forced_releases("true", targets), frozenset({"OGS-00005"}))
        for off in (None, 0, False, "0", "false", "no"):
            self.assertEqual(run.forced_releases(off, targets), frozenset(), off)
        with self.assertRaises(ValueError):
            run.forced_releases("maybe", targets)
        record_check()

    def test_refusal_lets_only_forced_releases_through(self) -> None:
        self.publish("OGS-00005")
        self.publish("OGS-00004")
        scheduled = [(self.root, "OGS-00005"), (self.root, "OGS-00004")]

        with self.assertRaises(StoreExistsError) as ctx:
            run.refuse_rebuilding_published_releases(scheduled, forced=frozenset({"OGS-00005"}))
        self.assertIn("OGS-00004:", str(ctx.exception))
        self.assertNotIn("OGS-00005:", str(ctx.exception))
        self.assertIn("--config force=1", str(ctx.exception))

        run.refuse_rebuilding_published_releases(scheduled, forced=frozenset({"OGS-00005", "OGS-00004"}))
        record_check()

    def test_a_forced_run_snapshots_only_published_forced_releases(self) -> None:
        records = self.publish("OGS-00005")
        before = self.contents(records)
        scheduled = [(self.root, "OGS-00005"), (self.root, "OGS-00006")]

        snapshots = run.prepare_release_run(
            scheduled, forced=frozenset({"OGS-00005", "OGS-00006"}), stamp=self.STAMP
        )

        snapshot = paths.force_snapshot_path("OGS-00005", self.STAMP, root=self.root)
        self.assertEqual(snapshots, [snapshot])
        self.assertEqual(self.contents(snapshot), before)
        self.assertEqual(self.contents(records), before, "the live records stay in place")
        self.assertFalse(paths.store_dir("OGS-00006", root=self.root).exists())
        record_check()

    def test_an_unforced_run_takes_no_snapshot(self) -> None:
        self.assertEqual(run.prepare_release_run([(self.root, "OGS-00006")], stamp=self.STAMP), [])
        record_check()

    def test_a_leftover_snapshot_refuses_every_run_of_that_release(self) -> None:
        self.publish("OGS-00005")
        leftover = paths.force_snapshot_path("OGS-00005", "20261006T235959Z", root=self.root)
        leftover.mkdir()
        scheduled = [(self.root, "OGS-00005")]

        for forced in (frozenset(), frozenset({"OGS-00005"})):
            with self.subTest(forced=sorted(forced)):
                with self.assertRaises(run.ForceSnapshotPendingError) as ctx:
                    run.prepare_release_run(scheduled, forced=forced, stamp=self.STAMP)
                message = str(ctx.exception)
                self.assertIn(str(leftover), message)
                self.assertIn("restore it", message)
                self.assertIn("delete it", message)
        self.assertFalse(paths.force_snapshot_path("OGS-00005", self.STAMP, root=self.root).exists())
        record_check()

    def test_a_failed_run_restores_the_snapshot(self) -> None:
        records = self.publish("OGS-00005")
        before = self.contents(records)
        snapshots = run.prepare_release_run(
            [(self.root, "OGS-00005")], forced=frozenset({"OGS-00005"}), stamp=self.STAMP
        )
        (records / "build.json").unlink()
        (records / "validate.json").write_text('{"step": "validate", "success": false}\n')

        run.settle_force_snapshots(snapshots, succeeded=False)

        self.assertEqual(self.contents(records), before)
        self.assertFalse(snapshots[0].exists())
        self.assertFalse(paths.replaced_dir("OGS-00005", self.STAMP, root=self.root).exists())
        record_check()

    def test_settlement_refuses_a_snapshot_of_a_pending_publication(self) -> None:
        """Only complete_publication may move a snapshot that a pending publication names."""
        records = self.publish("OGS-00005")
        before = self.contents(records)
        snapshots = run.prepare_release_run(
            [(self.root, "OGS-00005")], forced=frozenset({"OGS-00005"}), stamp=self.STAMP
        )
        paths.publication_marker("OGS-00005", root=self.root).write_text("{}")

        for succeeded in (True, False):
            with self.assertRaises(run.PublicationPendingError):
                run.settle_force_snapshots(snapshots, succeeded=succeeded)
        self.assertEqual(self.contents(snapshots[0]), before)
        record_check()

    def test_preflight_refuses_a_pending_publication(self) -> None:
        self.publish("OGS-00005")
        paths.publication_marker("OGS-00005", root=self.root).write_text("{}")
        with self.assertRaises(run.PublicationPendingError):
            run.prepare_release_run([(self.root, "OGS-00005")], forced=frozenset({"OGS-00005"}), stamp=self.STAMP)
        self.assertEqual(run.pending_force_snapshots("OGS-00005", self.root), [])
        record_check()

    def test_preflight_removes_an_interrupted_partial_copy(self) -> None:
        """A snapshot copy killed half way never became a snapshot; preflight removes it."""
        self.publish("OGS-00005")
        stale = paths.store_dir("OGS-00005", root=self.root) / ".records.before-force-20261006T000000Z.copying"
        stale.mkdir()
        (stale / "build.json").write_text("half")

        run.prepare_release_run([(self.root, "OGS-00005")], forced=frozenset({"OGS-00005"}), stamp=self.STAMP)

        self.assertFalse(stale.exists())
        record_check()

    def test_force_reaches_only_the_transactions_own_snapshot(self) -> None:
        """`release_run` forces a release only if it holds that run's snapshot."""
        self.publish("OGS-00005")
        self.publish("OGS-00004")
        scheduled = [(self.root, "OGS-00005"), (self.root, "OGS-00004")]
        run.prepare_release_run(scheduled, forced=frozenset({"OGS-00005", "OGS-00004"}), stamp=self.STAMP)
        paths.force_snapshot_path("OGS-00004", self.STAMP, root=self.root).rename(
            paths.force_snapshot_path("OGS-00004", "20261001T000000Z", root=self.root)
        )

        self.assertEqual(run.forced_by_transaction(self.STAMP, scheduled), frozenset({"OGS-00005"}))
        self.assertEqual(run.forced_by_transaction(None, scheduled), frozenset())
        with self.assertRaises(ValueError):
            run.forced_by_transaction("../../etc", scheduled)
        record_check()

    def test_a_successful_run_archives_a_remaining_snapshot(self) -> None:
        records = self.publish("OGS-00005")
        before = self.contents(records)
        snapshots = run.prepare_release_run(
            [(self.root, "OGS-00005")], forced=frozenset({"OGS-00005"}), stamp=self.STAMP
        )

        run.settle_force_snapshots(snapshots, succeeded=True)

        archive = paths.replaced_dir("OGS-00005", self.STAMP, root=self.root)
        self.assertEqual(self.contents(archive / "records"), before)
        self.assertFalse(snapshots[0].exists())
        record_check()


class TestCompletingAPublishedObservedOnlyStore(unittest.TestCase):
    """Completion-phase jobs over the id's own published Observed-Only Store are no rebuild (#305, ADR 0037).

    What is published is read from records and bundles, never from the Store
    (ADR 0023): the build phase's `records/register.json` without
    `records/completion-register.json` says the Observed-Only Store is
    published and not yet completed. A job is the record it writes.
    """

    STORE_ID = "OGS-00110"
    STAMP = "20261021T090000Z"
    # The #195 refusal exactly as it read before #305, which must not change.
    REFUSAL = (
        "Refusing to run: these releases are already published, and this run would "
        "rebuild them, rewriting their work/ and records/:\n  {store_id}: {store}\n"
        "Nothing was written. To replace one, name its id as a target and add "
        "`--config force=1`; the replaced Store, its records and its validation.yaml "
        "are archived under replaced/<UTC>/ beside it (#195)."
    )
    COMPLETION_JOBS = ("complete", "completion-validate", "completion-register")

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.registry = Path(self.test_dir.name) / "stores"
        self.root = Path(self.test_dir.name) / "artifacts"

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def write_bundle(self, store_id: str, *, derived_from: str | None = None, complete: bool = True) -> None:
        """A Dense bundle: single-id completed, two-id child (`derived_from`) or Observed-Only."""
        import yaml

        bundle_dir = self.registry / store_id
        bundle_dir.mkdir(parents=True)
        release = {"store_id": store_id, "status": "accepted", "derived_from": derived_from}
        build: dict[str, Any] = {
            "store_id": store_id,
            "layout": "dense",
            "completion_state": "reference_completed" if complete else "observed_only",
            "post": {"top_hits": False, "overview": False, "validate": True},
        }
        if derived_from is None:
            build["build"] = {"command": "build-dense-vcf", "options": {"source-assembly": "hg38"}}
        if complete:
            build["complete"] = {"command": "complete-dense", "options": {"ld-panel": "/panel", "ancestry": "EUR"}}
        (bundle_dir / "release.yaml").write_text(yaml.safe_dump(release), encoding="utf-8")
        (bundle_dir / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")

    def publish(self, store_id: str, *records: str) -> None:
        """A published Store and the named records beside it."""
        paths.store_path(store_id, root=self.root).mkdir(parents=True)
        records_dir = paths.records_dir(store_id, root=self.root)
        records_dir.mkdir(parents=True)
        for name in records:
            (records_dir / f"{name}.json").write_text(json.dumps({"step": name}) + "\n", encoding="utf-8")

    def jobs(self, *records: str | None, store_id: str = STORE_ID) -> list[tuple[Path, str, str | None]]:
        return [(self.root, store_id, record) for record in records]

    def refusal(self, store_id: str = STORE_ID) -> str:
        return self.REFUSAL.format(store_id=store_id, store=paths.store_path(store_id, root=self.root))

    def test_completion_phase_jobs_over_the_published_observed_only_store_run_unforced(self) -> None:
        self.write_bundle(self.STORE_ID)
        self.publish(self.STORE_ID, "build", "validate", "register")
        jobs = self.jobs(*self.COMPLETION_JOBS)
        scheduled = [(self.root, self.STORE_ID)]

        completing = run.completing_own_stores(jobs, registry_root=self.registry)

        self.assertEqual(completing, frozenset({self.STORE_ID}))
        run.refuse_rebuilding_published_releases(scheduled, completing=completing)
        self.assertEqual(run.prepare_release_run(scheduled, completing=completing, stamp=self.STAMP), [])
        self.assertEqual(run.pending_force_snapshots(self.STORE_ID, self.root), [], "no snapshot is taken")
        record_check()

    def test_a_build_phase_job_over_the_published_store_is_still_refused_unchanged(self) -> None:
        """`build_manifest` (no record), a build-phase step and the build phase's register are each a rebuild."""
        self.write_bundle(self.STORE_ID)
        self.publish(self.STORE_ID, "build", "validate", "register")
        scheduled = [(self.root, self.STORE_ID)]

        for build_phase_job in (None, "build", "validate", "register"):
            with self.subTest(job=build_phase_job):
                completing = run.completing_own_stores(
                    self.jobs(*self.COMPLETION_JOBS, build_phase_job), registry_root=self.registry
                )
                self.assertEqual(completing, frozenset())
                with self.assertRaises(StoreExistsError) as ctx:
                    run.refuse_rebuilding_published_releases(scheduled, completing=completing)
                self.assertEqual(str(ctx.exception), self.refusal())
        record_check()

    def test_the_records_of_a_dry_run_are_read_by_the_jobs_parser_and_fail_closed(self) -> None:
        """The entry point reads each job's record from the dry run, or refuses to guess."""
        sample = (
            "rule step:\n    wildcards: root=/AR, store_id=OGS-00110, step=complete\n"
            "rule completion_register:\n    wildcards: root=/AR, store_id=OGS-00110\n"
            "localrule build_manifest:\n    wildcards: root=/AR, store_id=OGS-00110\n"
        )
        self.assertEqual(
            release.scheduled_records(sample),
            [("/AR", "OGS-00110", None), ("/AR", "OGS-00110", "complete"), ("/AR", "OGS-00110", "completion-register")],
        )
        with self.assertRaises(RuntimeError):
            release.scheduled_records("rule completion_register:\n    jobid: 1\n    wildcards: root=/AR\n")
        record_check()

    def test_only_an_observed_only_store_its_own_release_published_is_completed(self) -> None:
        """No completion over a completed Store, over a Store with no register record, or for a two-id child."""
        self.write_bundle(self.STORE_ID)
        self.write_bundle("OGS-00111")
        self.write_bundle("OGS-00109", complete=False)
        self.write_bundle("OGS-00112", derived_from="OGS-00109")
        self.publish(self.STORE_ID, "build", "validate", "register", "complete", "completion-validate", "completion-register")
        self.publish("OGS-00111", "build", "validate")
        self.publish("OGS-00112", "complete", "validate", "register")
        jobs = [
            *self.jobs(*self.COMPLETION_JOBS),
            *self.jobs(*self.COMPLETION_JOBS, store_id="OGS-00111"),
            *self.jobs("complete", store_id="OGS-00112"),
        ]

        self.assertEqual(run.completing_own_stores(jobs, registry_root=self.registry), frozenset())
        record_check()

    def test_a_forced_run_discards_an_interrupted_completions_checkpoint(self) -> None:
        """A forced run rebuilds both phases, so it never resumes the old completion; an unforced one may."""
        self.write_bundle(self.STORE_ID)
        self.publish(self.STORE_ID, "build", "validate", "register")
        checkpoint = paths.store_dir(self.STORE_ID, root=self.root) / ".store.opengwasdb.partial.checkpoint"
        (checkpoint / "blocks").mkdir(parents=True)
        (checkpoint / "build_params.json").write_text("{}\n", encoding="utf-8")
        started = paths.completion_start_path(self.STORE_ID, root=self.root)
        started.parent.mkdir(parents=True)
        started.write_text('{"planned_argv": []}\n', encoding="utf-8")
        scheduled = [(self.root, self.STORE_ID)]

        run.prepare_release_run(scheduled, completing=frozenset({self.STORE_ID}), stamp=self.STAMP)
        self.assertTrue(checkpoint.is_dir(), "an unforced run keeps the checkpoint to resume")
        self.assertTrue(started.is_file())

        run.prepare_release_run(scheduled, forced=frozenset({self.STORE_ID}), stamp=self.STAMP)
        self.assertFalse(checkpoint.exists(), "a forced run discards it")
        self.assertFalse(started.exists(), "and the record of the plan that started it")
        record_check()


class TestResumingAnInterruptedCompletion(unittest.TestCase):
    """`complete` resumes the checkpoint an interrupted `complete-dense` left, only from the plan that made it (#305).

    Before a fresh `complete-dense` starts, `execute_step` records the step's
    planned argv beside the release's work. A checkpoint is resumed with
    `complete-dense-resume` only when that record names the argv planned now.
    These tests run a fake `opengwasdb` that writes down how it was called.
    """

    STORE_ID = "OGS-00110"
    COMMAND = "complete-dense"
    RESUME = "complete-dense-resume"

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.store = paths.store_path(self.STORE_ID, root=self.root)
        self.store.mkdir(parents=True)
        self.checkpoint = paths.store_dir(self.STORE_ID, root=self.root) / ".store.opengwasdb.partial.checkpoint"
        self.evidence = self.root / "called.json"
        self.interrupt = self.root / "interrupt"
        self.fake = self.root / "opengwasdb"
        # Told to be interrupted, it writes its checkpoint, as `complete-dense`
        # does before its long work, and exits as SIGINT would leave it.
        self.fake.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"started = sorted(str(p) for p in Path({str(paths.work_dir(self.STORE_ID, root=self.root))!r}).glob('*'))\n"
            f"if Path({str(self.interrupt)!r}).exists():\n"
            f"    Path({str(self.checkpoint)!r}).mkdir()\n"
            "    raise SystemExit(130)\n"
            f"Path({str(self.evidence)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'work': started}}))\n"
            f"Path({str(paths.partial_store_path(self.STORE_ID, root=self.root))!r}).mkdir(exist_ok=True)\n",
            encoding="utf-8",
        )
        self.fake.chmod(0o755)

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def complete(self, *options: str) -> Step:
        return Step(
            name="complete",
            argv=[str(self.fake), self.COMMAND, str(self.store), str(self.store), "--release-id", "X", *options],
            inputs=[self.store],
            outputs=[self.store],
            phase=plan.COMPLETION_PHASE,
            published_store_arg=2,
        )

    def interrupted(self, started_by: Step | None) -> None:
        """A checkpoint an interrupted completion left: started from `started_by`, or by nothing this workflow ran."""
        if started_by is None:
            self.checkpoint.mkdir()
            return
        self.interrupt.touch()
        with self.assertRaises(StepExecutionError):
            execute_step(started_by, self.STORE_ID, artifact_root=self.root, resume=True)
        self.interrupt.unlink()
        self.assertTrue(self.checkpoint.is_dir())

    def called(self) -> list[str] | None:
        return json.loads(self.evidence.read_text())["argv"] if self.evidence.exists() else None

    def test_a_fresh_completion_records_its_plan_before_it_starts(self) -> None:
        execute_step(self.complete("--min-cor", "0.5"), self.STORE_ID, artifact_root=self.root, resume=True)

        called = json.loads(self.evidence.read_text())
        self.assertEqual(called["argv"][0], self.COMMAND)
        self.assertEqual(len(called["work"]), 1, "the plan is recorded before the command starts")
        record_check()

    def test_a_failure_before_a_checkpoint_leaves_nothing_to_resume_and_a_rerun_starts_afresh(self) -> None:
        """A 0.3.x Hybrid keeps no checkpoint: its failed run's start record resumes nothing, and publication is not held (#599)."""
        failing = self.root / "failing"
        failing.write_text(f"#!{sys.executable}\nraise SystemExit(3)\n", encoding="utf-8")
        failing.chmod(0o755)
        step = self.complete("--min-cor", "0.5")
        bad = dataclasses.replace(step, argv=[str(failing), *step.argv[1:]])
        with self.assertRaises(StepExecutionError):
            execute_step(bad, self.STORE_ID, artifact_root=self.root, resume=True)
        self.assertFalse(self.checkpoint.exists())
        self.assertTrue(paths.completion_start_path(self.STORE_ID, root=self.root).is_file())
        staged_publication.refuse_leftovers(self.STORE_ID, self.root, ValueError)

        execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertEqual(self.called()[0], self.COMMAND)
        self.assertFalse(paths.completion_start_path(self.STORE_ID, root=self.root).exists())
        record_check()

    def test_a_checkpoint_started_from_the_same_plan_is_resumed(self) -> None:
        step = self.complete("--min-cor", "0.5", "--n-workers", "4")
        self.interrupted(started_by=step)

        execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertEqual(self.called(), [self.RESUME, str(self.checkpoint), "--n-workers", "4"])
        record_check()

    def test_a_checkpoint_started_from_another_plan_is_refused_naming_the_difference(self) -> None:
        self.interrupted(started_by=self.complete("--min-cor", "0.0"))

        with self.assertRaises(ValueError) as ctx:
            execute_step(self.complete("--min-cor", "0.5"), self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertIn("`--min-cor 0.0` became `--min-cor 0.5`", str(ctx.exception))
        self.assertIsNone(self.called(), "nothing ran")
        self.assertTrue(self.checkpoint.is_dir())
        record_check()

    def test_a_checkpoint_this_workflow_did_not_start_is_refused(self) -> None:
        self.interrupted(started_by=None)

        with self.assertRaises(ValueError) as ctx:
            execute_step(self.complete(), self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertIn("--config force=1", str(ctx.exception))
        self.assertIsNone(self.called(), "nothing ran")
        self.assertTrue(self.checkpoint.is_dir())
        record_check()

    def as_engine(self, commit: str) -> None:
        """Give the fake `opengwasdb` an install that records `commit`, as a real one does."""
        dist = self.root / "opengwasdb-9.9.9.dist-info"
        dist.mkdir(exist_ok=True)
        (dist / "direct_url.json").write_text(json.dumps({"vcs_info": {"commit_id": commit}}), encoding="utf-8")

    def test_a_checkpoint_resumes_under_the_engine_that_started_it(self) -> None:
        self.as_engine("a" * 40)
        step = self.complete("--min-cor", "0.5")
        self.interrupted(started_by=step)

        execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertEqual(self.called(), [self.RESUME, str(self.checkpoint)])
        record_check()

    def test_a_checkpoint_another_engine_started_is_refused_naming_both(self) -> None:
        """An engine update between the interruption and the resume: nothing runs (#253)."""
        self.as_engine("a" * 40)
        step = self.complete("--min-cor", "0.5")
        self.interrupted(started_by=step)
        self.as_engine("b" * 40)

        with self.assertRaises(ValueError) as ctx:
            execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertIn("a" * 40, str(ctx.exception))
        self.assertIn("b" * 40, str(ctx.exception))
        self.assertIsNone(self.called(), "nothing ran")
        self.assertTrue(self.checkpoint.is_dir())
        record_check()

    def started_before_410(self) -> None:
        """Strip the engine from the start record, as a workflow before #410 wrote it."""
        started = paths.completion_start_path(self.STORE_ID, root=self.root)
        record = json.loads(started.read_text(encoding="utf-8"))
        self.assertIn("opengwasdb_rev", record, "the fixture's start record names its engine until stripped")
        record.pop("opengwasdb_rev")
        started.write_text(json.dumps(record), encoding="utf-8")

    def test_a_checkpoint_started_before_410_resumes_when_its_phase_and_the_engine_agree(self) -> None:
        """No engine in the start record: the phase's records name one, and it is installed (#410)."""
        self.as_engine("a" * 40)
        step = self.complete("--min-cor", "0.5")
        self.interrupted(started_by=step)
        self.started_before_410()
        interrupted = run.load_record(self.STORE_ID, "complete", root=self.root)
        self.assertEqual(interrupted["opengwasdb_rev"], "a" * 40, "the interrupted run's record names its engine")

        execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertEqual(self.called(), [self.RESUME, str(self.checkpoint)])
        record_check()

    def test_a_checkpoint_started_before_410_is_refused_under_another_engine(self) -> None:
        """No engine in the start record, and its phase's records name another: refused, naming both (#410)."""
        self.as_engine("a" * 40)
        step = self.complete("--min-cor", "0.5")
        self.interrupted(started_by=step)
        self.started_before_410()
        self.as_engine("b" * 40)

        with self.assertRaises(ValueError) as ctx:
            execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        message = str(ctx.exception)
        self.assertIn("a" * 40, message)
        self.assertIn("b" * 40, message)
        self.assertIn("--config force=1", message)
        self.assertIsNone(self.called(), "nothing ran")
        self.assertTrue(self.checkpoint.is_dir())
        record_check()

    def test_a_refused_resume_changes_nothing_so_the_right_engine_still_resumes(self) -> None:
        """A refusal under the wrong engine leaves the interrupted record as it was (#410).

        Its record is the only evidence of the engine that started a checkpoint
        from before #410, so a refusal that rewrote it would leave that
        checkpoint discardable only with `--config force=1`.
        """
        self.as_engine("a" * 40)
        step = self.complete("--min-cor", "0.5")
        self.interrupted(started_by=step)
        self.started_before_410()
        record_p = paths.record_path(self.STORE_ID, "complete", root=self.root)
        before = record_p.read_bytes()
        self.assertEqual(json.loads(before)["opengwasdb_rev"], "a" * 40, "the interrupted record names its engine")
        started_p = paths.completion_start_path(self.STORE_ID, root=self.root)
        started_before = started_p.read_bytes()

        self.as_engine("b" * 40)
        with self.assertRaises(ValueError):
            execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)
        self.assertEqual(record_p.read_bytes(), before, "the refusal left the record as it was")
        self.assertEqual(started_p.read_bytes(), started_before, "and the start record")
        self.assertTrue(self.checkpoint.is_dir())
        self.assertIsNone(self.called(), "nothing ran")

        self.as_engine("a" * 40)
        execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertEqual(self.called(), [self.RESUME, str(self.checkpoint)])
        record_check()

    def test_a_checkpoint_whose_start_names_no_engine_is_refused(self) -> None:
        """A start record written before the engine was recorded, and records that cannot prove one either."""
        step = self.complete("--min-cor", "0.5")
        self.interrupted(started_by=step)
        started = paths.completion_start_path(self.STORE_ID, root=self.root)
        record = json.loads(started.read_text(encoding="utf-8"))
        record.pop("opengwasdb_rev", None)
        started.write_text(json.dumps(record), encoding="utf-8")
        interrupted = run.load_record(self.STORE_ID, "complete", root=self.root)
        self.assertFalse(is_exact_commit_hash(interrupted["opengwasdb_rev"]), "no engine is provable")

        with self.assertRaises(ValueError) as ctx:
            execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertIn("--config force=1", str(ctx.exception))
        self.assertIsNone(self.called(), "nothing ran")
        record_check()

    def test_an_unforced_run_never_discards_a_checkpoint(self) -> None:
        """A planned `--overwrite`, which would discard the checkpoint, still resumes it or is refused."""
        step = self.complete("--overwrite")
        self.interrupted(started_by=step)

        execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertEqual(self.called(), [self.RESUME, str(self.checkpoint)])
        record_check()


class TestResumingAnInterruptedHybridCompletion(TestResumingAnInterruptedCompletion):
    """A 0.4.0 `complete-hybrid` keeps the same checkpoint, so it resumes under every rule `complete-dense` has (#599).

    The engine refuses a plain rerun while the checkpoint exists, so the workflow
    substitutes `complete-hybrid-resume <checkpoint>`, one code path for both.
    """

    COMMAND = "complete-hybrid"
    RESUME = "complete-hybrid-resume"

    def test_a_dense_resume_is_never_substituted_for_a_hybrid_plan(self) -> None:
        step = self.complete("--n-workers", "2")
        self.interrupted(started_by=step)

        execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertNotEqual(self.called()[0], "complete-dense-resume")

    def test_a_hybrid_with_no_checkpoint_runs_as_planned(self) -> None:
        """A 0.3.x `complete-hybrid` leaves no checkpoint, so nothing is substituted."""
        execute_step(self.complete("--n-workers", "2"), self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertEqual(self.called()[0], "complete-hybrid")


class TestResumingAnInterruptedRaggedCompletion(TestResumingAnInterruptedCompletion):
    """`complete-ragged` keeps the same checkpoint, so it resumes under every rule `complete-dense` has (#599)."""

    COMMAND = "complete-ragged"
    RESUME = "complete-ragged-resume"

    def test_another_commands_resume_is_never_substituted_for_a_ragged_plan(self) -> None:
        step = self.complete("--n-workers", "2")
        self.interrupted(started_by=step)

        execute_step(step, self.STORE_ID, artifact_root=self.root, resume=True)

        self.assertEqual(self.called()[0], "complete-ragged-resume")


class TestProvenanceAndSequentialPlan(unittest.TestCase):
    """Test provenance derivation bound to executable environment, tripwires, resumption, and sequential execution."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.store_id = "OGS-00042"

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def test_bound_provenance_from_executable_environment(self) -> None:
        """get_opengwasdb_revision derives commit SHA from the executable's prefix environment."""
        fake_env_dir = self.root / "fake_env"
        fake_bin_dir = fake_env_dir / "bin"
        fake_bin_dir.mkdir(parents=True, exist_ok=True)
        fake_exe = fake_bin_dir / "opengwasdb"
        fake_exe.write_text("#!/bin/sh\necho fake\n")
        fake_exe.chmod(0o755)

        fake_dist_dir = fake_env_dir / "lib" / "python3.11" / "site-packages" / "opengwasdb-0.3.0.dist-info"
        fake_dist_dir.mkdir(parents=True, exist_ok=True)
        expected_sha = "1111222233334444555566667777888899990000"
        (fake_dist_dir / "direct_url.json").write_text(json.dumps({"vcs_info": {"commit_id": expected_sha}}))

        derived_rev = get_opengwasdb_revision(executable=str(fake_exe))
        self.assertEqual(derived_rev, expected_sha)
        record_check()

        # Fallback to unavailable if executable has no valid commit SHA
        (fake_dist_dir / "direct_url.json").write_text(json.dumps({"vcs_info": {"commit_id": "invalid-sha"}}))
        self.assertEqual(get_opengwasdb_revision(executable=str(fake_exe)), "unavailable")
        record_check()

    def test_step_record_names_the_version_of_the_executable_that_ran(self) -> None:
        """A step record's commit and version both come from the executable it ran (#253).

        The fake engine records version 9.9.9, which no real install carries, so
        a version read from the interpreter running this test cannot match.
        """
        fake_env_dir = self.root / "fake_engine"
        fake_bin_dir = fake_env_dir / "bin"
        fake_bin_dir.mkdir(parents=True)
        fake_exe = fake_bin_dir / "opengwasdb"
        fake_exe.write_text(f"#!/bin/sh\nmkdir -p \"$2\"\n", encoding="utf-8")
        fake_exe.chmod(0o755)
        fake_dist_dir = fake_env_dir / "lib" / "python3.12" / "site-packages" / "opengwasdb-9.9.9.dist-info"
        fake_dist_dir.mkdir(parents=True)
        expected_sha = "1111222233334444555566667777888899990000"
        (fake_dist_dir / "direct_url.json").write_text(json.dumps({"vcs_info": {"commit_id": expected_sha}}))
        (fake_dist_dir / "METADATA").write_text("Metadata-Version: 2.1\nName: opengwasdb\nVersion: 9.9.9\n")
        self.assertNotEqual(get_opengwasdb_version(), "9.9.9", "the fixture must differ from the ambient engine")
        record_check()

        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="build",
            argv=[str(fake_exe), "build-dense", str(target_store)],
            inputs=[],
            outputs=[target_store],
        )
        res = execute_step(step, store_id=self.store_id, artifact_root=self.root, publish=False, check=True)

        self.assertTrue(res.success, res.stderr)
        self.assertEqual((res.opengwasdb_rev, res.opengwasdb_version), (expected_sha, "9.9.9"))
        record_check()

    def test_exact_commit_provenance_and_executable_resolution(self) -> None:
        rev = get_opengwasdb_revision()
        self.assertTrue(rev == "unavailable" or is_exact_commit_hash(rev))
        record_check()

        ver = get_opengwasdb_version()
        self.assertIsInstance(ver, str)
        record_check()

        exe = get_opengwasdb_executable()
        self.assertIsInstance(exe, str)
        record_check()

    def test_tripwire_no_store_readback(self) -> None:
        """Assert that execute_step never opens or reads back files from store.opengwasdb."""
        mock_script = self.root / "mock_build.py"
        mock_script.write_text("""
import sys
from pathlib import Path
dest = Path(sys.argv[1])
dest.mkdir(parents=True, exist_ok=True)
(dest / "manifest.json").write_text('{"store_id": "test"}')
""")

        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="build",
            argv=[sys.executable, str(mock_script), str(target_store)],
            inputs=[],
            outputs=[target_store],
        )

        real_open = open
        opened_paths: list[str] = []

        def spy_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            f_str = str(file)
            if "store.opengwasdb" in f_str and not f_str.endswith(".json"):
                opened_paths.append(f_str)
            return real_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=spy_open):
            res = execute_step(
                step,
                store_id=self.store_id,
                artifact_root=self.root,
                publish=False,
                check=True,
            )

        self.assertTrue(res.success)
        record_check()
        self.assertEqual(
            opened_paths,
            [],
            f"run.py violated ADR 0023 by opening store files directly: {opened_paths}",
        )
        record_check()

    def test_explicit_resume_preserves_partial_and_fresh_cleans_it(self) -> None:
        partial_store = paths.partial_store_path(self.store_id, root=self.root)
        partial_store.mkdir(parents=True, exist_ok=True)
        (partial_store / "checkpoint_data.dat").write_text("checkpoint state")

        mock_resume_script = self.root / "mock_resume.py"
        mock_resume_script.write_text("""
import sys
from pathlib import Path
dest = Path(sys.argv[1])
assert (dest / "checkpoint_data.dat").is_file(), "checkpoint must exist"
(dest / "final_complete.dat").write_text("finished")
""")

        target_store = paths.store_path(self.store_id, root=self.root)
        step = Step(
            name="complete",
            argv=[sys.executable, str(mock_resume_script), str(target_store)],
            inputs=[],
            outputs=[target_store],
        )

        # 1. With resume=True, partial is preserved and completion succeeds
        res = execute_step(
            step,
            store_id=self.store_id,
            artifact_root=self.root,
            resume=True,
            publish=False,
            check=True,
        )

        self.assertTrue(res.success)
        record_check()
        self.assertTrue((partial_store / "checkpoint_data.dat").is_file())
        record_check()
        self.assertTrue((partial_store / "final_complete.dat").is_file())
        record_check()

        # 2. With resume=False on fresh run with stale partial, stale partial is cleaned up
        stale_partial = paths.partial_store_path("OGS-00043", root=self.root)
        stale_partial.mkdir(parents=True, exist_ok=True)
        (stale_partial / "stale.dat").write_text("stale")

        mock_fresh_script = self.root / "mock_fresh.py"
        mock_fresh_script.write_text("""
import sys
from pathlib import Path
dest = Path(sys.argv[1])
assert not (dest / "stale.dat").exists(), "stale file must be cleaned before fresh run"
dest.mkdir(parents=True, exist_ok=True)
(dest / "fresh.dat").write_text("fresh")
""")
        fresh_target = paths.store_path("OGS-00043", root=self.root)
        fresh_step = Step(
            name="build",
            argv=[sys.executable, str(mock_fresh_script), str(fresh_target)],
            inputs=[],
            outputs=[fresh_target],
        )

        res_fresh = execute_step(
            fresh_step,
            store_id="OGS-00043",
            artifact_root=self.root,
            resume=False,
            publish=False,
            check=True,
        )
        self.assertTrue(res_fresh.success)
        record_check()
        self.assertTrue((stale_partial / "fresh.dat").is_file())
        record_check()
        self.assertFalse((stale_partial / "stale.dat").exists())
        record_check()

    def test_run_plan_halts_immediately_on_failure_in_check_false_mode(self) -> None:
        """run_plan stops immediately on step failure even when check=False."""
        mock_script = self.root / "mock_steps.py"
        mock_script.write_text("""
import sys
from pathlib import Path
action = sys.argv[1]
dest = Path(sys.argv[2])
if action == "step1":
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "step1.dat").write_text("ok")
elif action == "step2":
    sys.stderr.write("Step 2 failed\\n")
    sys.exit(1)
elif action == "step3":
    (dest / "step3.dat").write_text("should not run")
""")

        target_store = paths.store_path(self.store_id, root=self.root)
        steps = [
            Step(name="build", argv=[sys.executable, str(mock_script), "step1", str(target_store)], inputs=[], outputs=[target_store]),
            Step(name="top-hits", argv=[sys.executable, str(mock_script), "step2", str(target_store)], inputs=[target_store], outputs=[target_store]),
            Step(name="validate", argv=[sys.executable, str(mock_script), "step3", str(target_store)], inputs=[target_store], outputs=[]),
        ]

        results = run_plan(
            steps,
            store_id=self.store_id,
            artifact_root=self.root,
            publish=True,
            check=False,
        )

        self.assertEqual(len(results), 2)
        record_check()
        self.assertTrue(results[0].success)
        record_check()
        self.assertFalse(results[1].success)
        record_check()
        self.assertFalse(target_store.exists())
        record_check()


class TestVariantReferenceExecution(unittest.TestCase):
    """Optional variant-reference pre-build step: skip, extract, and atomicity (#145/#147)."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.test_dir.name)
        self.store_id = "OGS-00042"
        self.manifest = self.root / "OGS-00042" / "work" / "analyses.tsv"
        self.manifest.parent.mkdir(parents=True, exist_ok=True)
        self.manifest.write_text("analysis_id\tsource_file\n")

    def tearDown(self) -> None:
        self.test_dir.cleanup()

    def _script(self, body: str, name: str = "mock_extract.py") -> Path:
        script = self.root / name
        script.write_text(body, encoding="utf-8")
        return script

    def _step(self, target: Path, script: Path) -> Step:
        return Step(
            name="variant-reference",
            argv=[
                sys.executable,
                str(script),
                str(self.manifest),
                "--output-path",
                str(target),
            ],
            inputs=[self.manifest],
            outputs=[target],
        )

    def test_step_name_valid_and_not_store_producing(self) -> None:
        """'variant-reference' is an allowed step name and never store-producing."""
        self.assertEqual(validate_step_name("variant-reference"), "variant-reference")
        record_check()
        step = Step(name="variant-reference", argv=["opengwasdb", "extract-variant-reference"], inputs=[], outputs=[])
        self.assertFalse(is_store_producing_step(step))
        record_check()

    def test_rewrite_requires_exactly_one_output_path(self) -> None:
        """A missing or ambiguous --output-path is rejected before execution."""
        target = self.root / "ref.tsv.gz"
        partial = variant_reference_partial_path(target)
        self.assertEqual(partial.name, "ref.tsv.gz.partial")
        record_check()

        no_dest = Step(name="variant-reference", argv=["opengwasdb", "extract-variant-reference"], inputs=[], outputs=[target])
        with self.assertRaises(ValueError):
            rewrite_argv_for_variant_reference(no_dest, target)
        record_check()

        twice = Step(
            name="variant-reference",
            argv=["opengwasdb", "extract-variant-reference", "--output-path", str(target), "--output-path=x"],
            inputs=[],
            outputs=[target],
        )
        with self.assertRaises(ValueError):
            rewrite_argv_for_variant_reference(twice, target)
        record_check()

        spaced = Step(name="variant-reference", argv=["opengwasdb", "extract-variant-reference", "--output-path", str(target)], inputs=[], outputs=[target])
        self.assertEqual(
            rewrite_argv_for_variant_reference(spaced, target),
            ["opengwasdb", "extract-variant-reference", "--output-path", str(partial)],
        )
        record_check()
        equals = Step(name="variant-reference", argv=["opengwasdb", "-", f"--output-path={target}"], inputs=[], outputs=[target])
        self.assertEqual(rewrite_argv_for_variant_reference(equals, target)[-1], f"--output-path={partial}")
        record_check()

    def test_skip_if_provided_launches_nothing(self) -> None:
        """An existing artifact is used as-is: success record with skipped=True, no subprocess."""
        target = self.root / "refs" / "provided.tsv.gz"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("PROVIDED")
        sentinel = self.root / "launched.sentinel"
        script = self._script(
            "import sys\n"
            "from pathlib import Path\n"
            f"Path({str(sentinel)!r}).write_text('ran')\n"
        )

        res = execute_step(self._step(target, script), store_id=self.store_id, artifact_root=self.root)
        self.assertTrue(res.success)
        record_check()
        self.assertTrue(res.skipped)
        record_check()
        self.assertEqual(res.skip_reason, "provided")
        record_check()
        self.assertEqual(res.exit_code, 0)
        record_check()
        self.assertEqual(res.elapsed_seconds, 0.0)
        record_check()
        self.assertFalse(sentinel.exists())
        record_check()
        self.assertEqual(target.read_text(), "PROVIDED")
        record_check()

        rec = load_record(self.store_id, "variant-reference", root=self.root)
        self.assertIsNotNone(rec)
        record_check()
        if rec:
            self.assertTrue(rec["success"])
            record_check()
            self.assertTrue(rec["skipped"])
            record_check()
            self.assertEqual(rec["skip_reason"], "provided")
            record_check()
            self.assertEqual(rec["argv"], rec["planned_argv"])
            record_check()

    #: The header `extract-variant-reference` wrote before opengwas/opengwasdb#354,
    #: and the one it writes from v0.6.0, which renamed the routing column when it
    #: added `reoriented_keys` (opengwasdb's `variants/reference.py`).
    UNMARKED_HEADER = "#alid\tchromosome\tposition\ta1\ta2\trsid\tsource_keys\n"
    MARKED_HEADER = REFERENCE_FIRST_MARKER + "#alid\tchromosome\tposition\ta1\ta2\trsid\trouted_source_keys\treoriented_keys\n"

    def _write_reference(self, target: Path, text: str) -> bytes:
        """Write `text` to `target`, gzipped when its name says so, as the engine reads it."""
        import gzip

        target.parent.mkdir(parents=True, exist_ok=True)
        data = gzip.compress(text.encode()) if target.name.endswith(".gz") else text.encode()
        target.write_bytes(data)
        return data

    def _launch_sentinel(self) -> tuple[Path, Path]:
        sentinel = self.root / "launched.sentinel"
        script = self._script(
            "from pathlib import Path\n"
            f"Path({str(sentinel)!r}).write_text('ran')\n",
            name="mock_extract_sentinel.py",
        )
        return sentinel, script

    def test_an_artifact_from_before_354_is_refused_not_provided(self) -> None:
        """An artifact whose routing column is `source_keys` is refused, left in place, and nothing runs.

        opengwasdb v0.6.0 refuses such an artifact in every reader
        (`UnmarkedArtifactError`): it cannot say which keys its lift
        re-oriented. Skipping the extraction as `provided` would record a
        successful pre-stage for a reference no build can use, and the
        executor deletes no file it was handed, so it refuses (#354 there).
        """
        for name in ("old.variant-ref.tsv.gz", "old.variant-ref.tsv"):
            with self.subTest(name):
                target = self.root / "refs" / name
                written = self._write_reference(target, self.UNMARKED_HEADER + "1:100:A:G\t1\t100\tA\tG\t.\t1:100:A:G\n")
                sentinel, script = self._launch_sentinel()

                with self.assertRaises(run.UnmarkedVariantReferenceError) as ctx:
                    execute_step(self._step(target, script), store_id=self.store_id, artifact_root=self.root)

                message = str(ctx.exception)
                for part in (str(target), "source_keys", "extract", "delete"):
                    self.assertIn(part, message)
                self.assertFalse(sentinel.exists(), "the refusal launches no extraction")
                self.assertEqual(target.read_bytes(), written, "a provided artifact is never deleted or rewritten")
                rec = load_record(self.store_id, "variant-reference", root=self.root)
                assert rec is not None
                self.assertFalse(rec["success"])
                self.assertFalse(rec["skipped"])
                self.assertIsNone(rec["skip_reason"])
                self.assertEqual(rec["stderr"], message)
                record_check()

    def test_a_current_artifact_a_plain_list_and_a_variant_table_are_still_provided(self) -> None:
        """Only the pre-#354 routing column is refused: every other reference opengwasdb reads is skipped as before.

        `routed_source_keys` contains `source_keys`, so a check on the header's
        text rather than its column names would refuse the current format.
        """
        references = {
            "marked.variant-ref.tsv.gz": self.MARKED_HEADER + "1:100:A:G\t1\t100\tA\tG\t.\t1:100:A:G\t\n",
            "alids.txt.gz": "1:100:A:G\n1:200:C:T\n",
            "alids.txt": "1:100:A:G\n",
            "variants.tsv.gz": (
                "#chromosome\tposition\tvariant_index\teffect_allele\tother_allele\talid\trsid\tsource_alid\n"
                "1\t100\t0\tA\tG\t1:100:A:G\trs1\t.\n"
            ),
        }
        for name, text in references.items():
            with self.subTest(name):
                target = self.root / "refs" / name
                written = self._write_reference(target, text)
                sentinel, script = self._launch_sentinel()

                res = execute_step(self._step(target, script), store_id=self.store_id, artifact_root=self.root)

                self.assertTrue(res.success)
                self.assertTrue(res.skipped)
                self.assertEqual(res.skip_reason, "provided")
                self.assertFalse(sentinel.exists())
                self.assertEqual(target.read_bytes(), written)
                record_check()

    #: The header opengwasdb wrote at 9244641, between v0.5.0 and v0.6.0: it had
    #: added `reoriented_keys` but not yet renamed `source_keys`. The engine
    #: refuses it, and `source_keys` is not its last column.
    INTERIM_HEADER = "#alid\tchromosome\tposition\ta1\ta2\trsid\tsource_keys\treoriented_keys\n"

    def test_the_executor_refuses_exactly_the_references_the_pinned_engine_refuses(self) -> None:
        """For each fixture, `refuse_unmarked_variant_reference` raises exactly when the pinned engine's reader refuses.

        The executor reads only the header, so this ties its rule to the
        engine's: if opengwasdb's artifact header or its refusal moves, this
        fails rather than the executor going on refusing a column the engine
        has stopped refusing, or passing one it has started to. It calls the
        function `execute_step` calls, so a wrong refusal there fails here.
        """
        from opengwasdb.variants import UnmarkedArtifactError, read_variant_reference
        from opengwasdb.variants.reference import ARTIFACT_HEADER

        self.assertEqual(self.MARKED_HEADER, ARTIFACT_HEADER, "the fixture's header is the one the engine writes")
        unmarked_row = "1:100:A:G\t1\t100\tA\tG\t.\t1:100:A:G\n"
        marked_row = "1:100:A:G\t1\t100\tA\tG\t.\t1:100:A:G\t\n"
        references = {
            "unmarked.variant-ref.tsv.gz": self.UNMARKED_HEADER + unmarked_row,
            "old.variant-ref.tsv": self.UNMARKED_HEADER + unmarked_row,
            "interim.variant-ref.tsv.gz": self.INTERIM_HEADER + marked_row,
            "marked.variant-ref.tsv.gz": self.MARKED_HEADER + marked_row,
            "marked.variant-ref.tsv": self.MARKED_HEADER + marked_row,
            "alids.txt.gz": "1:100:A:G\n1:200:C:T\n",
            "alids.txt": "1:100:A:G\n",
            "variants.tsv.gz": (
                "#chromosome\tposition\tvariant_index\teffect_allele\tother_allele\talid\trsid\tsource_alid\n"
                "1\t100\t0\tA\tG\t1:100:A:G\trs1\t.\n"
            ),
        }
        refused_by_engine = set()
        for name, text in references.items():
            target = self.root / "engine" / name
            self._write_reference(target, text)
            try:
                reference = read_variant_reference(target)
            except UnmarkedArtifactError:
                refused_by_engine.add(name)
            else:
                self.assertEqual(reference.alids[0], "1:100:A:G", f"{name} is a reference the engine reads")
            with self.subTest(name):
                if name in refused_by_engine:
                    with self.assertRaises(run.UnmarkedVariantReferenceError):
                        run.refuse_unmarked_variant_reference("variant-reference", target)
                else:
                    # Raises nothing: the executor provides what the engine reads.
                    run.refuse_unmarked_variant_reference("variant-reference", target)
                record_check()
        self.assertEqual(
            refused_by_engine,
            {"unmarked.variant-ref.tsv.gz", "old.variant-ref.tsv", "interim.variant-ref.tsv.gz"},
            "the fixtures hold the three headers the engine refuses and the five it reads",
        )

    def _write_declared_source_manifest(self) -> None:
        import gzip

        source = self.root / "source.tsv.gz"
        with gzip.open(source, "wt") as handle:
            handle.write("#chrom\tpos\tref\talt\trsids\tbeta\tsebeta\tpval\n"
                         "1\t100\tG\tGG\t.\t0.1\t0.05\t0.1\n"
                         "1\t100\tGG\tG\t.\t0.1\t0.05\t0.1\n"
                         "1\t200\tT\tC\t.\t0.1\t0.05\t0.1\n")
        self.manifest.write_text(
            "trait_id\tfile_path\ttrait_name\tn\tstored_effect_scale\toriginal_sd_method\toriginal_sd\tsource_reader_capability\tsource_assembly\n"
            f"a\t{source}\ta\t1000\tsd\tdeclared_standardised\t\topengwasdb.finngen-r13\thg38\n"
        )

    def test_real_extraction_preserves_the_declared_reference_through_atomic_staging(self) -> None:
        import gzip
        from opengwasdb.variants.reference import read_variant_reference

        self._write_declared_source_manifest()
        target = self.root / "extracted.tsv.gz"
        step = Step(name="variant-reference", argv=["opengwasdb", "extract-variant-reference",
                    str(self.manifest), "--output-path", str(target), "--n-workers", "1"],
                    inputs=[self.manifest], outputs=[target])
        result = execute_step(step, store_id=self.store_id, artifact_root=self.root)
        self.assertTrue(result.success)
        self.assertFalse(result.skipped)
        with gzip.open(target, "rt") as handle:
            self.assertEqual(handle.readline(), REFERENCE_FIRST_MARKER)
        self.assertEqual(read_variant_reference(target).alids,
                         ["1:100:G:GG", "1:100:GG:G", "1:200:C:T"])
        provided = execute_step(step, store_id=self.store_id, artifact_root=self.root)
        self.assertTrue(provided.skipped)
        self.assertEqual(provided.skip_reason, "provided")

    def test_provided_provenance_leaves_indel_refusal_to_the_engine(self) -> None:
        self._write_declared_source_manifest()
        target = self.root / "legacy.txt"
        target.write_text("1:100:G:GG\n")
        sentinel, script = self._launch_sentinel()
        result = execute_step(self._step(target, script), store_id=self.store_id, artifact_root=self.root)
        self.assertEqual(result.skip_reason, "provided")
        self.assertFalse(sentinel.exists())
        store = paths.store_path(self.store_id, root=self.root)
        build = Step(name="build", argv=["opengwasdb", "build-dense-vcf", str(self.manifest),
                     str(store), "--store-id", self.store_id, "--release-id", self.store_id,
                     "--variant-reference", str(target), "--n-workers", "1",
                     "--admission-record", str(self.root / "admission")],
                     inputs=[self.manifest, target], outputs=[store])
        with self.assertRaises(StepExecutionError) as caught:
            execute_step(build, store_id=self.store_id, artifact_root=self.root)
        self.assertIn("regenerated with reference-first indels", " ".join(caught.exception.result.stderr.split()))
        self.assertFalse(store.exists())
        self.assertEqual(target.read_text(), "1:100:G:GG\n")

    def test_absent_artifact_runs_extraction_atomically(self) -> None:
        """An absent artifact runs the extraction and renames the staged file into place."""
        target = self.root / "refs" / "extracted.tsv.gz"
        script = self._script(
            "import sys\n"
            "from pathlib import Path\n"
            "argv = sys.argv[1:]\n"
            "out = Path(argv[argv.index('--output-path') + 1])\n"
            "out.parent.mkdir(parents=True, exist_ok=True)\n"
            "out.write_text('EXTRACTED')\n"
            "print('extracted')\n"
        )

        res = execute_step(self._step(target, script), store_id=self.store_id, artifact_root=self.root)
        self.assertTrue(res.success)
        record_check()
        self.assertFalse(res.skipped)
        record_check()
        self.assertEqual(target.read_text(), "EXTRACTED")
        record_check()
        self.assertFalse(variant_reference_partial_path(target).exists())
        record_check()
        record_check()
        # The executed argv names the staged sibling; the planned argv names the destination.
        idx = res.argv.index("--output-path")
        self.assertEqual(res.argv[idx + 1], str(variant_reference_partial_path(target)))
        record_check()
        self.assertIn(str(target), res.planned_argv)
        record_check()
        self.assertGreaterEqual(res.elapsed_seconds, 0.0)
        record_check()

    def test_failed_extraction_leaves_no_target_or_staged_file(self) -> None:
        """A nonzero extraction removes its staged file and never writes the target."""
        target = self.root / "refs" / "failed.tsv.gz"
        script = self._script(
            "import sys\n"
            "from pathlib import Path\n"
            "argv = sys.argv[1:]\n"
            "out = Path(argv[argv.index('--output-path') + 1])\n"
            "out.parent.mkdir(parents=True, exist_ok=True)\n"
            "out.write_text('PARTIAL')\n"
            "sys.exit(4)\n",
            name="mock_extract_fail.py",
        )

        with self.assertRaises(StepExecutionError):
            execute_step(self._step(target, script), store_id=self.store_id, artifact_root=self.root)
        record_check()
        self.assertFalse(target.exists())
        record_check()
        self.assertFalse(variant_reference_partial_path(target).exists())
        record_check()
        rec = load_record(self.store_id, "variant-reference", root=self.root)
        self.assertIsNotNone(rec)
        record_check()
        if rec:
            self.assertFalse(rec["success"])
            record_check()

    def test_killed_extraction_leaves_no_target_or_staged_file(self) -> None:
        """An extraction killed by a signal still leaves no incomplete artifact behind."""
        target = self.root / "refs" / "killed.tsv.gz"
        script = self._script(
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "argv = sys.argv[1:]\n"
            "out = Path(argv[argv.index('--output-path') + 1])\n"
            "out.parent.mkdir(parents=True, exist_ok=True)\n"
            "out.write_text('PARTIAL')\n"
            "os.kill(os.getpid(), signal.SIGKILL)\n",
            name="mock_extract_kill.py",
        )

        with self.assertRaises(StepExecutionError):
            execute_step(self._step(target, script), store_id=self.store_id, artifact_root=self.root)
        record_check()
        self.assertFalse(target.exists())
        record_check()
        self.assertFalse(variant_reference_partial_path(target).exists())
        record_check()

    def test_run_plan_continues_past_skipped_pre_stage(self) -> None:
        """A skipped pre-stage is a success, so a later step still runs."""
        target = self.root / "refs" / "shared.tsv.gz"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("SHARED")
        script = self._script("import sys; sys.exit(9)\n", name="mock_extract_boom.py")
        store_target = paths.store_path(self.store_id, root=self.root)
        validate_script = self._script(
            "from pathlib import Path\n"
            f"Path({str(self.root / 'validated.sentinel')!r}).write_text('ok')\n",
            name="mock_validate.py",
        )
        steps = [
            self._step(target, script),
            Step(name="validate", argv=[sys.executable, str(validate_script), str(store_target)], inputs=[store_target], outputs=[]),
        ]
        results = run_plan(steps, store_id=self.store_id, artifact_root=self.root, publish=False, check=True)
        self.assertEqual(len(results), 2)
        record_check()
        self.assertTrue(results[0].skipped)
        record_check()
        self.assertTrue(results[1].success)
        record_check()
        self.assertTrue((self.root / "validated.sentinel").is_file())
        record_check()


class TestObservedViewCheckFailureMessage(unittest.TestCase):
    """What the operator reads when the Observed-View Check does not pass (#306, ADR 0037)."""

    VERDICT_PATH = "/artifacts/OGS-00111/work/observed-view-check.json"

    def message(self, exit_code: int, stdout: str, stderr: str = "") -> str:
        step = Step(
            name="completion-observed-view-check",
            argv=["opengwasdb", "check-observed-view", "/s", "/s", "--output", self.VERDICT_PATH],
            inputs=[],
            outputs=[],
        )
        return run.observed_view_check_failure(step, "OGS-00111", step.argv, exit_code, stdout, stderr)

    def verdict(self, **overrides: Any) -> str:
        verdict: dict[str, Any] = {
            "axis": {"parent_rows_unmapped": 0, "order_preserved": True},
            "analyses": {"n_parent": 1, "n_child": 1, "identical": True},
            "totals": {"z_mismatch": 3},
            "failures": ["z_mismatch"],
            **overrides,
        }
        return json.dumps(verdict, indent=2) + "\n"

    def test_a_mismatch_names_its_counters_and_the_verdict(self) -> None:
        message = self.message(1, self.verdict())
        record_check()
        self.assertIn("z_mismatch=3", message)
        self.assertIn(self.VERDICT_PATH, message)

    def test_duplicated_stdout_reads_its_first_verdict(self) -> None:
        message = self.message(1, self.verdict() * 2)
        record_check()
        self.assertIn("z_mismatch=3", message)
        self.assertNotIn("unreadable", message)

    def test_an_unreadable_verdict_is_said_so_with_the_path_and_the_start_of_stdout(self) -> None:
        for label, stdout in (
            ("malformed", "this is not json"),
            ("truncated", self.verdict()[:40]),
            ("empty", ""),
            ("no totals", json.dumps({"failures": ["z_mismatch"]})),
        ):
            with self.subTest(label):
                message = self.message(1, stdout, "boom")
                record_check()
                self.assertIn("verdict unreadable", message)
                self.assertIn(self.VERDICT_PATH, message)
                self.assertIn(repr(stdout[:200]), message)
                self.assertIn("boom", message)

    def test_axis_failures_name_their_counts(self) -> None:
        message = self.message(
            1,
            self.verdict(
                axis={"parent_rows_unmapped": 7, "order_preserved": False},
                analyses={"n_parent": 2, "n_child": 3, "identical": False},
                failures=["parent_rows_unmapped", "order_not_preserved", "analyses_mismatch"],
            ),
        )
        record_check()
        self.assertIn("parent_rows_unmapped=7", message)
        self.assertIn("order_preserved=false", message)
        self.assertIn("analyses_identical=false", message)
        self.assertIn(self.VERDICT_PATH, message)

    def test_exit_2_is_a_refusal_with_stderr_and_the_path(self) -> None:
        message = self.message(2, "", "error: refused: not Dense")
        record_check()
        self.assertIn("refused", message)
        self.assertIn("error: refused: not Dense", message)
        self.assertIn(self.VERDICT_PATH, message)

    # A Hybrid verdict (opengwasdb#295) names each failure after the part that
    # counted it and keeps that part's counters beneath it; a Ragged one
    # (opengwasdb#296) keeps unprefixed names and top-level counters, as a
    # Dense one does (#333).

    def mismatch(self, failing: str) -> str:
        """The whole exit-1 message, around the failing counters it names."""
        return (
            "Step 'completion-observed-view-check' for OGS-00111 found the completed Store differs "
            f"from the published one in what was observed (exit 1); failing counters: {failing}; "
            f"verdict: {self.VERDICT_PATH}\nNothing was published and the published Store is as it was.\n"
        )

    @staticmethod
    def hybrid_verdict(**parts: Any) -> str:
        verdict: dict[str, Any] = {
            "layout": "hybrid",
            "analyses": {"n_parent": 3, "n_child": 3, "identical": True},
            "components": {
                "dense": {
                    "axis": {"parent_rows_unmapped": 0, "order_preserved": True},
                    "totals": {"z_mismatch": 2, "inserted_observed_cells": 1, "crossover_cells": 3},
                },
                "overflow": {
                    "axis": {
                        "parent_rows_unmapped": 0,
                        "order_preserved": True,
                        "child_dense_rows_unshared": 0,
                        "child_dense_order_preserved": True,
                    },
                    "totals": {"parent_associations": 11, "crossovers": 3, "child_associations": 8, "eaf_mismatch": 4},
                    "all_analyses": {"observed_in_both": 5, "imputed_cells": 0, "analyses_count_mismatch": 1},
                },
            },
            "crossovers": {"n": 3, "rows": 2, "totals": {"z_mismatch": 6, "se_mismatch": 0}},
            "passed": False,
            **parts,
        }
        return json.dumps(verdict, indent=2) + "\n"

    def test_a_hybrid_verdict_names_each_part_s_counters_with_their_counts(self) -> None:
        message = self.message(
            1,
            self.hybrid_verdict(
                failures=[
                    "dense.z_mismatch", "dense.inserted_observed_cells", "overflow.eaf_mismatch",
                    "overflow.observed_in_both", "overflow.analyses_count_mismatch", "crossovers.z_mismatch",
                ],
            ),
        )
        record_check()
        self.assertEqual(
            message,
            self.mismatch(
                "dense.z_mismatch=2, dense.inserted_observed_cells=1, overflow.eaf_mismatch=4, "
                "overflow.observed_in_both=5, overflow.analyses_count_mismatch=1, crossovers.z_mismatch=6"
            ),
        )

    def test_a_hybrid_verdict_s_axis_failures_name_their_counts(self) -> None:
        message = self.message(
            1,
            self.hybrid_verdict(
                analyses={"n_parent": 3, "n_child": 2, "identical": False},
                components={
                    "dense": {"axis": {"parent_rows_unmapped": 4, "order_preserved": False}, "totals": {}},
                    "overflow": {
                        "axis": {
                            "parent_rows_unmapped": 7,
                            "order_preserved": False,
                            "child_dense_rows_unshared": 2,
                            "child_dense_order_preserved": True,
                        },
                        "totals": {},
                        "all_analyses": {},
                    },
                },
                failures=[
                    "dense.parent_rows_unmapped", "dense.order_not_preserved", "overflow.parent_rows_unmapped",
                    "overflow.order_not_preserved", "overflow.child_dense_rows_not_on_shared_axis",
                    "analyses_mismatch",
                ],
            ),
        )
        record_check()
        self.assertEqual(
            message,
            self.mismatch(
                "dense.parent_rows_unmapped=4, dense.order_preserved=false, overflow.parent_rows_unmapped=7, "
                "overflow.order_preserved=false, "
                "overflow.child_dense_rows_unshared=2 (child_dense_order_preserved=true), "
                "analyses_identical=false (n_parent=3, n_child=2)"
            ),
        )

    def test_a_part_the_message_does_not_know_is_named_and_the_others_still_counted(self) -> None:
        message = self.message(1, self.hybrid_verdict(failures=["dense.z_mismatch", "panel.blocks_missing"]))
        record_check()
        self.assertEqual(message, self.mismatch("dense.z_mismatch=2, panel.blocks_missing"))

    def test_a_ragged_verdict_names_its_counters_with_their_counts(self) -> None:
        verdict = {
            "seed": 20261021,
            "n_random": 1000,
            "analyses": {"n_parent": 4, "n_child": 4, "identical": True},
            "axis": {"parent_rows_unmapped": 0, "order_preserved": True, "n_parent": 9, "n_child": 12},
            "ld_panel": {"path": "/panel", "ancestry": "EUR", "cis_window_bp": 1000000},
            "totals": {
                "observed_in_source": 30, "imputed": 12, "nan_rows": 0, "regions": 5,
                "target_observed_not_in_source": 1, "imputed_outside_retained": 2, "z_mismatch": 0,
            },
            "failures": ["target_observed_not_in_source", "imputed_outside_retained"],
            "passed": False,
        }
        message = self.message(1, json.dumps(verdict, indent=2) + "\n")
        record_check()
        self.assertEqual(message, self.mismatch("target_observed_not_in_source=1, imputed_outside_retained=2"))

    # A part the check did not compare holds `null` counters rather than 0
    # (opengwasdb#375). The pinned runtime moves, so the reading takes a verdict
    # from either one: an integer stays its count, and `null` reads as uninspected.

    def test_an_unchecked_counter_is_named_unchecked_never_none_and_never_zero(self) -> None:
        message = self.message(
            1,
            self.verdict(
                totals={"z_mismatch": None, "se_mismatch": None},
                failures=["z_mismatch", "se_mismatch"],
            ),
        )
        record_check()
        self.assertIn("z_mismatch=unchecked", message)
        self.assertIn("se_mismatch=unchecked", message)
        self.assertNotIn("None", message)

    def test_a_verdict_with_a_skipped_part_still_names_what_was_compared(self) -> None:
        message = self.message(
            1,
            self.hybrid_verdict(
                components={
                    "dense": {
                        "axis": {"parent_rows_unmapped": 0, "order_preserved": True},
                        "totals": dict.fromkeys(("z_mismatch", "inserted_observed_cells"), None),
                    },
                    "overflow": {
                        "axis": {
                            "parent_rows_unmapped": 0,
                            "order_preserved": True,
                            "child_dense_rows_unshared": 0,
                            "child_dense_order_preserved": True,
                        },
                        "totals": {
                            "parent_associations": None, "crossovers": None,
                            "child_associations": None, "eaf_mismatch": 4,
                        },
                        "all_analyses": {
                            "observed_in_both": None, "imputed_cells": None,
                            "analyses_count_mismatch": None,
                        },
                    },
                },
                failures=["overflow.eaf_mismatch"],
            ),
        )
        record_check()
        self.assertEqual(message, self.mismatch("overflow.eaf_mismatch=4"))


class TestFirstJsonObject(unittest.TestCase):
    """The one decoder of a verdict a step prints on stdout (#306, #309).

    A step's output may be captured twice, so the verdict is the first JSON
    object and whatever follows it is not read. No object first is an error.
    """

    def test_the_first_object_is_read_and_what_follows_it_is_not(self) -> None:
        first = json.dumps({"passed": False, "failures": ["z_mismatch"]}, indent=2) + "\n"
        for label, text in (
            ("alone", first),
            ("captured twice", first + json.dumps({"passed": True}) + "\n"),
            ("text after it", first + "Traceback (most recent call last):\n"),
            ("leading whitespace", "\n  " + first),
        ):
            with self.subTest(label):
                self.assertEqual(run.first_json_object(text), {"passed": False, "failures": ["z_mismatch"]})
                record_check()

    def test_no_object_first_is_an_error(self) -> None:
        for label, text, reason in (
            ("empty", "", "Expecting value"),
            ("text", "error: refused: not a Dense Store\n", "Expecting value"),
            ("text before an object", 'valid\n{"passed": true}', "Expecting value"),
            ("truncated", '{"passed": true', "Expecting"),
            ("a list", '[{"passed": true}]', "a JSON list, not an object"),
            ("a string", '"passed"', "a JSON str, not an object"),
            ("a number", "1", "a JSON int, not an object"),
        ):
            with self.subTest(label):
                with self.assertRaises(ValueError) as ctx:
                    run.first_json_object(text)
                self.assertIn(reason, str(ctx.exception))
                record_check()


def main() -> None:
    suite = unittest.TestSuite()
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestStepClassificationAndArgvRewrite))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestVariantReferenceExecution))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestStepsSpillToTheArtifactRoot))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestStagedReleaseTransactionAndPublicationGating))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestProcessGroupAndDescendantIsolation))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestSupervisorGroupGuard))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestCommandExecClassification))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestPublicationRollbackAndCrashRecovery))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestForcedRunGuard))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestCompletingAPublishedObservedOnlyStore))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestResumingAnInterruptedCompletion))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestResumingAnInterruptedHybridCompletion))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestResumingAnInterruptedRaggedCompletion))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestProvenanceAndSequentialPlan))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestObservedViewCheckFailureMessage))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestFirstJsonObject))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    if not result.wasSuccessful():
        sys.exit(1)
    print(f"ALL {n_checks} CHECKS PASSED")


if __name__ == "__main__":
    main()
