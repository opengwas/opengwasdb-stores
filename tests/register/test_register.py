#!/usr/bin/env python3
"""Tests for ogstores.register: validation.yaml assembly, argv drift, and registration safety (Issue #117).

Verifies the central contracts of ADR 0022 and ADR 0023:
1. `validation.yaml` is written atomically only by `register`; failed runs leave any previous
   `validation.yaml` completely intact.
2. Observed measurements (format_version, n_variants, n_analyses, n_associations,
   association_coverage, reference_assembly, store_bytes, build_elapsed_s, validate_status,
   and a Hybrid build's rsid_conflicts) are harvested from step records, an unreported
   key as null (#322).
3. Argv drift check fails and names the exact difference when executed argv differs from plan.
   Staging normalization applies (store.opengwasdb.partial -> store.opengwasdb).
4. `complete-dense-resume` is accepted as a legitimate divergence for planned `complete-dense`
   and recorded as `resumed: true` in validation.yaml.
5. Strict seam compliance: `register` opens NO Store and re-runs NO validation (proven via tripwires).
6. Atomic publication: invokes `run.publish_store()` upon successful registration.
7. Only this run's findings (#195): the verdict, checks, warnings and errors come from
   `opengwasdb validate --format json`; nothing is carried from the previous record.
8. A completion phase deletes the Store it replaces, only over a passing Observed-View Check,
   and archives its records and the check's verdict; a forced run archives the Store (#309).
"""

from __future__ import annotations

import builtins
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import yaml

from ogstores import bundle, manifest, paths, register, release_identity, run
from ogstores import store_info as store_info_module
from ogstores.bundle import Bundle
from ogstores.plan import OBSERVED_VIEW_CHECK_STEP, Step, plan
from ogstores.register import (
    ArgvDriftError,
    AssociationCoverageMismatchError,
    MissingRecordError,
    RegisterError,
    StepFailedError,
    check_argv_drift,
    harvest_observed_measurements,
    normalize_executed_argv_for_staging,
    register_release,
)


# `opengwasdb info <store> --format json [--fingerprint]` as an engine that honoured
# its record's `--release-id` answers it (#627): the Store id is the directory's,
# the release_id the one its Store-producing record ran with, and the fingerprint, like the engine's, covers file sizes and
# not bytes. A Store keeps the id it was first reported with, in its own `~release_id`
# file (`ENGINE_STUB_FILE`, named to sort after a Store's own files), as the engine reads it from inside the Store wherever it is moved; a Store
# published before the records a fixture writes names its own (`built_as`). No engine runs; it reads only records, never a Store file. The
# kill-at-boundary children install it too (`KILL_REGISTER_SCRIPT`).
ENGINE_INFO_SOURCE = """
def engine_info(argv):
    import hashlib, json, subprocess
    from pathlib import Path
    if list(argv[1:2]) != ["info"]:
        return subprocess.CompletedProcess(argv, 2, "", "not stubbed")
    store = Path(argv[2])
    component = store.name == "dense"
    store = store.parent if component else store
    if not store.is_dir():
        return subprocess.CompletedProcess(argv, 2, "", f"{store}: no Store")
    records = store.parent / "records"

    def ran(name):
        try:
            record = json.loads((records / name).read_text())
        except (OSError, ValueError):
            return None
        for argv_ in (record.get("argv") or [], record.get("planned_argv") or []):
            ids = [argv_[i + 1] for i, token in enumerate(argv_[:-1]) if token == "--release-id"]
            if ids:
                return ids[-1]
        return None

    # A staged Store is the completion's once the build phase registered; the
    # published one is, once the completion phase registered. A derived
    # release's build phase runs `complete`.
    completed = (records / ("register.json" if store.name.endswith(".partial") else "completion-register.json")).exists()
    release_id = (completed and ran("complete.json")) or ran("build.json") or ran("complete.json")
    # A Store keeps the id it was first reported with wherever it moves, as the
    # engine reads it from inside the Store: the stub writes it there.
    own = store / "~release_id"
    if own.is_file():
        release_id = own.read_text().strip()
    elif release_id is not None:
        own.write_text(release_id)
    if completed and ran("complete.json"):
        payload_provenance = {"source_release_id": ran("build.json")}
    else:
        payload_provenance = {}
    payload = {"store_id": store.parent.name + ("-dense" if component else ""), "release_id": release_id,
               "provenance": payload_provenance}
    if "--fingerprint" in argv:
        sizes = sorted((str(p.relative_to(store)), p.stat().st_size) for p in store.rglob("*") if p.is_file())
        payload["fingerprint"] = {"algorithm": "stub", "sha256": hashlib.sha256(repr(sizes).encode()).hexdigest()}
    if "--content-digest" in argv:  # the locked engine's digest of every byte (#627)
        files = sorted((str(p.relative_to(store)), p.read_bytes()) for p in store.rglob("*") if p.is_file())
        payload["content_digest"] = {"algorithm": "opengwasdb-store-content-sha256-v1",
                                     "sha256": hashlib.sha256(repr(files).encode()).hexdigest()}
    return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
"""
exec(ENGINE_INFO_SOURCE)
ENGINE_STUB_FILE = "~release_id"


def setUpModule() -> None:
    patcher = patch.object(store_info_module, "_default_runner", engine_info)  # noqa: F821 (from ENGINE_INFO_SOURCE)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def built_as(store: Path, release_id: str) -> None:
    """Name the id a published Store was built with, which the records of a later build no longer name."""
    (store / ENGINE_STUB_FILE).write_text(release_id, encoding="utf-8")


def with_format(version: str) -> Callable[[Any], subprocess.CompletedProcess[str]]:
    """The engine stand-in, also reporting `format_version`."""
    def info(argv: Any) -> subprocess.CompletedProcess[str]:
        answer = engine_info(argv)  # noqa: F821
        return subprocess.CompletedProcess(argv, 0, json.dumps({**json.loads(answer.stdout), "format_version": version}), "")
    return info


def reporting(release_id: str) -> Callable[[Any], subprocess.CompletedProcess[str]]:
    """The engine stand-in, reporting `release_id` for a staged Store whose records it cannot tell apart."""
    def info(argv: Any) -> subprocess.CompletedProcess[str]:
        answer = engine_info(argv)  # noqa: F821
        payload = json.loads(answer.stdout) if answer.returncode == 0 else None
        if payload is None or not str(argv[2]).endswith(".partial"):
            return answer
        return subprocess.CompletedProcess(argv, 0, json.dumps({**payload, "release_id": release_id}), "")
    return info


def observed_view_verdict(*, passed: bool) -> str:
    """An Observed-View Check verdict as `opengwasdb check-observed-view` prints it: indented JSON."""
    failures = [] if passed else ["z_mismatch"]
    verdict = {"seed": 20261021, "totals": {"z_mismatch": 0 if passed else 3}, "failures": failures, "passed": passed}
    return json.dumps(verdict, indent=2) + "\n"


def create_test_bundle_and_records(
    temp_dir: Path,
    store_id: str = "OGS-00042",
    *,
    layout: str = "dense",
    completion_state: str = "observed_only",
    command: str = "build-dense-vcf",
    derived_from: str | None = None,
    options: dict[str, Any] | None = None,
    post: dict[str, Any] | None = None,
    variant_reference: object = None,
    custom_records: dict[str, dict[str, Any]] | None = None,
    build_command: str = "build-dense-vcf",
    build_options: dict[str, Any] | None = None,
    coverage: str = "gwas",
    indexed_subsets: list[dict[str, Any]] | None = None,
    release_revision: int | None = None,
) -> tuple[Bundle, Path, Path]:
    """Helper to create a test bundle with staged artifact directories and valid execution records.

    `release_revision` gives the release fresh release_ids: a staged Store that
    replaces a validated release publishes under one, never the served one (#627).
    """
    stores_root = temp_dir / "stores"
    artifact_root = temp_dir / "artifacts"
    store_bundle_dir = stores_root / store_id
    store_bundle_dir.mkdir(parents=True, exist_ok=True)
    records_dir = artifact_root / store_id / "records"
    records_dir.mkdir(parents=True, exist_ok=True)

    rel_dict = {
        "store_id": store_id,
        "label": f"test-{store_id}",
        "status": "candidate",
        "source_collection_id": "test-collection",
        "association_coverage": coverage,
        "derived_from": derived_from,
        "created_at": "2026-08-18T08:51:59Z",
        "description": "Test release",
        "source_snapshot_id": "test-snapshot",
        "release_kind": "pilot",
        "generator": {"command": "test-gen"},
    }

    default_post = (
        {"top_hits": False, "rho": False, "overview": True, "validate": True}
        if completion_state == "reference_completed"
        else {"top_hits": True, "rho": False, "overview": True, "validate": True}
    )
    bld_dict: dict[str, Any] = {
        "store_id": store_id,
        "layout": layout,
        "completion_state": completion_state,
        "post": post or default_post,
        "artifacts": {"root": str(artifact_root)},
    }
    if completion_state == "reference_completed":
        bld_dict["complete"] = {"command": command, "options": options or {"ancestry": "EUR"}}
        if derived_from is None:
            # One id, published twice: the build phase comes first (ADR 0037).
            bld_dict["build"] = {
                "command": build_command,
                "options": build_options or {"source-assembly": "hg38"},
            }
    else:
        bld_dict["build"] = {"command": command, "options": options or {"source-assembly": "hg38"}}
    if variant_reference is not None:
        block_key = "complete" if completion_state == "reference_completed" else "build"
        bld_dict[block_key]["variant_reference"] = variant_reference
    if indexed_subsets is not None:
        bld_dict["indexed_subsets"] = indexed_subsets
    if release_revision is not None:
        bld_dict["release_revision"] = release_revision

    with open(store_bundle_dir / "release.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(rel_dict, f)
    with open(store_bundle_dir / "build.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(bld_dict, f)

    analyses_p = store_bundle_dir / "analyses.tsv"
    analyses_p.write_text("analysis_id\tsource_file\nana1\t/path/to/file1.vcf.gz\nana2\t/path/to/file2.vcf.gz\n")

    b = bundle.load(store_id, registry_root=stores_root)
    planned_steps = plan(b, artifact_root=artifact_root)

    # Create staging .partial directory so publication works
    partial_p = paths.partial_store_path(store_id, root=artifact_root)
    partial_p.mkdir(parents=True, exist_ok=True)

    # Populate valid execution records for all planned steps
    for step in planned_steps:
        if custom_records and step.name in custom_records:
            rec_data = custom_records[step.name]
        else:
            # As staging runs it: every Store token but the published Store a
            # completion step reads becomes the staged path (ADR 0037). Only a
            # token that *is* the Store, alone or after `=`, is staged, so the
            # Admission record beside it keeps its final path (#428).
            store_token = str(paths.store_path(store_id, root=artifact_root))
            executed_argv = [
                token
                if index == step.published_store_arg
                or not (token == store_token or token.endswith(f"={store_token}"))
                else token[: -len(store_token)] + str(partial_p)
                for index, token in enumerate(step.argv)
            ]
            if step.name == "variant-reference" and step.outputs:
                staged = str(run.variant_reference_partial_path(step.outputs[0]))
                executed_argv = [
                    staged if token == str(step.outputs[0]) else token
                    for token in executed_argv
                ]
            stdout_payload = ""
            if step.name in ("build", "complete"):
                stdout_payload = json.dumps({"n_variants": 1000, "n_analyses": 2, "format_version": "1.0"}) + "\n"
            elif step.name in ("clump", "completion-clump"):
                # What `opengwasdb clump` prints (#526): the counts `register` records.
                stdout_payload = json.dumps(
                    {"analyses": 2, "clumped": 2, "n_loci_5e8": 16, "n_unclumped_5e8": 3}
                ) + "\n"
            elif step.name in ("validate", "completion-validate"):
                # The shape `opengwasdb validate --format json` prints (#195).
                stdout_payload = json.dumps({"errors": [], "ok": True, "warnings": []}) + "\n"
            elif step.name == OBSERVED_VIEW_CHECK_STEP:
                stdout_payload = observed_view_verdict(passed=True)

            rec_data = {
                "step": step.name,
                "store_id": store_id,
                "exit_code": 0,
                "success": True,
                "start_time": "2026-09-14T12:00:00Z",
                "end_time": "2026-09-14T12:00:05Z",
                "elapsed_seconds": 5.0,
                "argv": executed_argv,
                "planned_argv": list(step.argv),
                "inputs": [str(p) for p in step.inputs],
                "outputs": [str(p) for p in step.outputs],
                "opengwasdb_rev": "a9e8bc825af692cdb5bb7cba39d56d11654fcebe",
                "opengwasdb_version": "0.3.0",
                "opengwasdb_executable": "/fake/bin/opengwasdb",
                "stdout": stdout_payload,
                "stderr": "",
                "record_path": str(paths.record_path(store_id, step.name, root=artifact_root)),
            }
        rec_file = paths.record_path(store_id, step.name, root=artifact_root)
        run.write_record_atomically(rec_data, rec_file)

    return b, stores_root, artifact_root


class TestStagedRegistration(unittest.TestCase):
    def test_registration_refuses_a_hard_linked_validation_record(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        live, live_registry, serving = create_test_bundle_and_records(tmp / "serving-checkout")
        staged, registry, stage = create_test_bundle_and_records(tmp / "staged-checkout")
        serving_record = live.root / "validation.yaml"
        original = b"status: passed\n"
        serving_record.write_bytes(original)
        staged_record = staged.root / "validation.yaml"
        staged_record.hardlink_to(serving_record)
        with patch.dict(os.environ, {
            "OPENGWASDB_SERVING_ARTIFACT_ROOT": str(serving),
            "OPENGWASDB_SERVING_REGISTRY_ROOT": str(live_registry),
        }):
            with self.assertRaisesRegex(paths.StageIsolationError, "hard link"):
                register_release(staged, registry_root=registry, artifact_root=stage)
        self.assertTrue(staged_record.samefile(serving_record))
        self.assertEqual(serving_record.read_bytes(), original)
        self.assertFalse(paths.publication_marker(staged.store_id, root=stage).exists())
        self.assertFalse(paths.store_path(staged.store_id, root=stage).exists())

    def test_registration_refuses_serving_bundle_and_validation_record_aliases(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        live, live_registry, serving = create_test_bundle_and_records(tmp / "serving-checkout", "OGS-00041")
        staged, registry, stage = create_test_bundle_and_records(tmp / "staged-checkout")
        staged_validation = staged.root / "validation.yaml"
        initial = b"status: passed\nobserved: {format_version: '0.3.0'}\n"
        staged_validation.write_bytes(initial)
        live_validation = live.root / "validation.yaml"
        with patch.dict(os.environ, {
            "OPENGWASDB_SERVING_ARTIFACT_ROOT": str(serving),
            "OPENGWASDB_SERVING_REGISTRY_ROOT": str(live_registry),
        }):
            live_validation.symlink_to(staged_validation)
            try:
                with self.assertRaises(paths.StageIsolationError) as refused:
                    register_release(staged, registry_root=registry, artifact_root=stage)
                self.assertIn(str(live_validation), str(refused.exception))
                self.assertEqual(live_validation.read_bytes(), initial)
            finally:
                live_validation.unlink()

            live.root.rename(tmp / "original-serving-bundle")
            live.root.symlink_to(staged.root, target_is_directory=True)
            with self.assertRaises(paths.StageIsolationError) as refused:
                register_release(staged, registry_root=registry, artifact_root=stage)
            self.assertIn(str(live.root), str(refused.exception))
            self.assertEqual(live_validation.read_bytes(), initial)

        self.assertTrue(paths.partial_store_path(staged.store_id, root=stage).is_dir())
        self.assertFalse(paths.store_path(staged.store_id, root=stage).exists())
        self.assertFalse(paths.record_path(staged.store_id, "register", root=stage).exists())

    def test_registration_refuses_an_aliased_store_or_validation_record_and_can_retry(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        live, live_registry, serving = create_test_bundle_and_records(tmp / "serving-checkout")
        # Serving serves OGS-00042, so the staged rebuild takes the next release_id (#627).
        staged, registry, stage = create_test_bundle_and_records(tmp / "staged-checkout", release_revision=2)
        live_validation = live.root / "validation.yaml"
        live_validation.write_text("status: passed\nobserved: {format_version: '0.3.0'}\n")
        live_before = {p: p.read_bytes() for p in serving.rglob("*") if p.is_file()}
        live_before[live_validation] = live_validation.read_bytes()
        stage_validation = staged.root / "validation.yaml"
        stage_validation.symlink_to(live_validation)
        alias = tmp / "serving-alias"
        alias.symlink_to(serving, target_is_directory=True)

        with patch.dict(os.environ, {
            "OPENGWASDB_SERVING_ARTIFACT_ROOT": str(serving),
            "OPENGWASDB_SERVING_REGISTRY_ROOT": str(live_registry),
        }):
            with self.assertRaisesRegex(ValueError, "stage isolation"):
                register_release(staged, registry_root=registry, artifact_root=alias)
            with self.assertRaisesRegex(ValueError, "stage isolation"):
                register_release(staged, registry_root=registry, artifact_root=stage)
            self.assertTrue(stage_validation.is_symlink())
            self.assertFalse(paths.publication_marker(staged.store_id, root=stage).exists())
            self.assertTrue(paths.partial_store_path(staged.store_id, root=stage).is_dir())
            self.assertFalse(paths.store_path(staged.store_id, root=stage).exists())
            stage_validation.unlink()
            recorded = register_release(staged, registry_root=registry, artifact_root=stage)

        self.assertEqual(recorded["status"], "passed")
        self.assertTrue(paths.store_path(staged.store_id, root=stage).is_dir())
        self.assertTrue(paths.record_path(staged.store_id, "register", root=stage).is_file())
        live_after = {p: p.read_bytes() for p in serving.rglob("*") if p.is_file()}
        live_after[live_validation] = live_validation.read_bytes()
        self.assertEqual(live_after, live_before)


class TestRegisterExecutionAndSafety(unittest.TestCase):
    """Test register_release assembly, atomic write safety, and observed measurements."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_validation_yaml_written_only_by_register_atomic_safety(self) -> None:
        """validation.yaml is written atomically only on register success; failed run leaves previous intact."""
        # The previous record served OGS-00042, so this build takes a fresh release_id (#627).
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00042", release_revision=2)
        val_yaml_p = b.root / "validation.yaml"

        # Pre-populate an existing validation.yaml
        initial_val_data = {
            "status": "passed_with_warnings",
            "validated_at": "2026-08-01T10:00:00Z",
            "custom_sentinel_key": "must_be_preserved_on_failure",
            "checks": {"schema": "passed", "files": "passed"},
        }
        with open(val_yaml_p, "w", encoding="utf-8") as f:
            yaml.safe_dump(initial_val_data, f)

        # 1. Simulate failure: corrupt a step record (make it fail)
        build_rec_p = paths.record_path("OGS-00042", "build", root=artifact_root)
        corrupt_rec = json.loads(build_rec_p.read_text(encoding="utf-8"))
        corrupt_rec["exit_code"] = 1
        corrupt_rec["success"] = False
        run.write_record_atomically(corrupt_rec, build_rec_p)

        with self.assertRaises(StepFailedError):
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        # Assert existing validation.yaml was completely untouched
        current_data = yaml.safe_load(val_yaml_p.read_text(encoding="utf-8"))
        self.assertEqual(current_data["custom_sentinel_key"], "must_be_preserved_on_failure")
        self.assertEqual(current_data["status"], "passed_with_warnings")

        # 2. Fix the step record and execute register_release successfully
        corrupt_rec["exit_code"] = 0
        corrupt_rec["success"] = True
        run.write_record_atomically(corrupt_rec, build_rec_p)

        val_result = register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        self.assertEqual(val_result["status"], "passed")

        # Verify validation.yaml was written atomically and contains merged data
        updated_data = yaml.safe_load(val_yaml_p.read_text(encoding="utf-8"))
        self.assertEqual(updated_data["status"], "passed")
        self.assertEqual(updated_data["observed"]["validate_status"], "passed")
        self.assertEqual(updated_data["observed"]["format_version"], "1.0")

        # Verify records/register.json was produced
        reg_rec_p = paths.record_path("OGS-00042", "register", root=artifact_root)
        self.assertTrue(reg_rec_p.is_file())
        reg_json = json.loads(reg_rec_p.read_text(encoding="utf-8"))
        self.assertEqual(reg_json["step"], "register")
        self.assertTrue(reg_json["success"])

    def test_n_analyses_fallback_counts_built_manifest_not_audit_table(self) -> None:
        """The n_analyses fallback counts the derived manifest, never the bundle's excluded rows (ADR 0025)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00049")

        # The bundle keeps an excluded audit row; the derived manifest drops it.
        (b.root / "analyses.tsv").write_text(
            "analysis_id\tsource_file\texclude_from_build\n"
            "ana1\t/path/to/file1.vcf.gz\t\n"
            "EXCLUDED\t/path/to/excluded.vcf.gz\ttrue\n"
            "ana2\t/path/to/file2.vcf.gz\t\n",
            encoding="utf-8",
        )
        manifest.materialise_build_manifest(
            b.analyses_path,
            paths.build_manifest_path("OGS-00049", root=artifact_root),
            paths.build_manifest_sidecar_path("OGS-00049", root=artifact_root),
        )

        # Strip n_analyses from every record's stdout so the manifest fallback runs.
        for step_name in ("build", "validate"):
            rec_p = paths.record_path("OGS-00049", step_name, root=artifact_root)
            rec = json.loads(rec_p.read_text(encoding="utf-8"))
            payload = json.loads(rec["stdout"]) if rec.get("stdout", "").strip() else {}
            payload.pop("n_analyses", None)
            rec["stdout"] = json.dumps(payload) + "\n"
            run.write_record_atomically(rec, rec_p)

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        self.assertEqual(val_data["observed"]["n_analyses"], 2)

    def test_observed_measurements_harvested_from_records(self) -> None:
        """Measurements come from the build record; validate's JSON carries only its verdict (#195)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00043")

        build_rec_p = paths.record_path("OGS-00043", "build", root=artifact_root)
        build_rec = json.loads(build_rec_p.read_text(encoding="utf-8"))
        build_rec["stdout"] = json.dumps({
            "format_version": "1.0",
            "n_variants": 12500,
            "n_analyses": 50,
        }) + "\n"
        build_rec["elapsed_seconds"] = 10.5
        run.write_record_atomically(build_rec, build_rec_p)

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        obs = val_data["observed"]

        self.assertEqual(obs["format_version"], "1.0")
        self.assertEqual(obs["n_variants"], 12500)
        self.assertEqual(obs["n_analyses"], 50)
        self.assertIsNone(
            obs["n_associations"],
            "a Dense build that reports no association count records null, never "
            "n_variants x n_analyses: matrix cells are not associations (#322)",
        )
        self.assertEqual(obs["validate_status"], "passed")
        self.assertGreater(obs["build_elapsed_s"], 10.0)

    def test_the_builds_rsid_conflict_counts_are_recorded(self) -> None:
        """A Hybrid build's rsid harvest is carried in counts, never its sample of variants (#225)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td, "OGS-00053", layout="hybrid", command="build-hybrid", post=HYBRID_POST
        )
        set_build_stdout(
            "OGS-00053",
            artifact_root,
            {
                "n_variants": 1000,
                "n_analyses": 2,
                "format_version": "0.2.0",
                "rsid_conflicts": {
                    "policy": "drop",
                    "n_keys": 99577,
                    "n_variants": 99577,
                    "sample": [{"key": "1:905:C:T", "names": ["rs199633771", "rs1"]}],
                },
            },
        )

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertEqual(
            val_data["observed"]["rsid_conflicts"],
            {"policy": "drop", "n_keys": 99577, "n_variants": 99577},
            "the counts and the policy are the measurement; the sample names variants",
        )

    def test_a_build_that_reported_no_rsid_conflicts_records_none(self) -> None:
        """A record with no `rsid_conflicts` block leaves the key absent, not zero (#225).

        Absence means the builder reported no such block at all -- one older than
        the option, or a non-Hybrid one. A Hybrid build that compared no names
        across sources still reports the block, with null counts, and those are
        written.
        """
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td, "OGS-00054", layout="hybrid", command="build-hybrid", post=HYBRID_POST
        )
        set_build_stdout(
            "OGS-00054",
            artifact_root,
            {"n_variants": 1000, "n_analyses": 2, "format_version": "0.2.0"},
        )

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertNotIn("rsid_conflicts", val_data["observed"])

    def test_reported_rsid_conflict_nulls_are_recorded_as_nulls(self) -> None:
        """A build that compared no names reports null counts, and the record keeps null, not 0 (#225)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td, "OGS-00055", layout="hybrid", command="build-hybrid", post=HYBRID_POST
        )
        set_build_stdout(
            "OGS-00055",
            artifact_root,
            {
                "n_variants": 1000,
                "n_analyses": 2,
                "format_version": "0.2.0",
                "rsid_conflicts": {"policy": "refuse", "n_keys": None, "n_variants": None},
            },
        )

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertEqual(
            val_data["observed"]["rsid_conflicts"],
            {"policy": "refuse", "n_keys": None, "n_variants": None},
        )

    def test_a_reported_association_count_is_recorded_as_reported(self) -> None:
        """n_associations is the builder's reported count, not a value register derives (#322)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00058")
        set_step_stdout("OGS-00058", "build", artifact_root, {
            "n_variants": 12500,
            "n_analyses": 50,
            "n_associations": 424242,
        })

        written = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        self.assertEqual(written["observed"]["n_associations"], 424242)

    def test_association_coverage_and_reference_assembly_come_from_the_build_report(self) -> None:
        """Both come from the producing step's stdout JSON, under the keys register reads (#322).

        The coverage is the one `release.yaml` declares, because that is the
        value the builder was given (`--association-coverage`, ADR 0040); a
        report of any other value is refused, below.
        """
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00059",
            layout="ragged",
            command="build-ragged-ssf",
            post=RAGGED_POST,
            coverage="signals_only",
        )
        set_step_stdout("OGS-00059", "build", artifact_root, {
            "n_variants": 1000,
            "n_analyses": 2,
            "association_coverage": "signals_only",
            "reference_assembly": "GRCh38",
        })

        written = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        self.assertEqual(written["observed"]["association_coverage"], "signals_only")
        self.assertEqual(written["observed"]["reference_assembly"], "GRCh38")

    def test_the_completion_step_reports_association_coverage_and_reference_assembly(self) -> None:
        """A completion command's stdout JSON is read the same way a build's is (#322)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00060",
            completion_state="reference_completed",
            command="complete-dense",
            derived_from="OGS-00042",
        )
        set_step_stdout("OGS-00060", "complete", artifact_root, {
            "n_variants": 1000,
            "n_analyses": 2,
            "n_associations": 7,
            "association_coverage": "gwas",
            "reference_assembly": "GRCh37",
        })

        written = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        self.assertEqual(written["observed"]["association_coverage"], "gwas")
        self.assertEqual(written["observed"]["reference_assembly"], "GRCh37")
        self.assertEqual(written["observed"]["n_associations"], 7)

    def test_a_reported_coverage_other_than_the_declared_one_is_refused(self) -> None:
        """The Store is not the release its bundle describes, and both values are named (#341)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00064",
            layout="ragged",
            command="build-ragged-ssf",
            post=RAGGED_POST,
            coverage="signals_only",
        )
        set_step_stdout("OGS-00064", "build", artifact_root, {
            "n_variants": 1000,
            "n_analyses": 2,
            "association_coverage": "cis_and_signals",
        })

        with self.assertRaises(AssociationCoverageMismatchError) as ctx:
            register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        message = str(ctx.exception)
        self.assertIn("cis_and_signals", message, "the reported value is named")
        self.assertIn("signals_only", message, "the declared value is named")
        self.assertFalse((b.root / "validation.yaml").exists(), "nothing is written")

    def test_unreported_association_coverage_and_reference_assembly_are_null(self) -> None:
        """A key the producing step does not print is recorded as null, present rather than omitted."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00061")

        written = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        self.assertIn("association_coverage", written["observed"])
        self.assertIn("reference_assembly", written["observed"])
        self.assertIsNone(written["observed"]["association_coverage"])
        self.assertIsNone(written["observed"]["reference_assembly"])

    def test_a_malformed_association_count_is_refused(self) -> None:
        """A present n_associations that is not a non-negative int fails, naming the key and step."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00062")
        for value in ("424242", True, -1):
            with self.subTest(value=value):
                set_step_stdout("OGS-00062", "build", artifact_root, {
                    "n_variants": 1000,
                    "n_analyses": 2,
                    "n_associations": value,
                })

                with self.assertRaises(RegisterError) as ctx:
                    register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

                self.assertIn("n_associations", str(ctx.exception))
                self.assertIn("build", str(ctx.exception))
                self.assertFalse((b.root / "validation.yaml").exists(), "nothing is written")

    def test_malformed_coverage_or_assembly_is_refused(self) -> None:
        """A present coverage or assembly that is not a non-empty string fails, naming key and step."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00063")
        for key in ("association_coverage", "reference_assembly"):
            for value in (3, "", ["full"]):
                with self.subTest(key=key, value=value):
                    set_step_stdout("OGS-00063", "build", artifact_root, {
                        "n_variants": 1000,
                        "n_analyses": 2,
                        key: value,
                    })

                    with self.assertRaises(RegisterError) as ctx:
                        register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

                    self.assertIn(key, str(ctx.exception))
                    self.assertIn("build", str(ctx.exception))
                    self.assertFalse((b.root / "validation.yaml").exists(), "nothing is written")

    def test_build_environment_names_the_engine_the_steps_ran(self) -> None:
        """validation.yaml names the engine the step records ran, not the one on PATH (#253).

        The fixture records name commit `a9e8bc8…` at 0.3.0, which no real
        install carries, so an identity read from PATH at register time differs.
        """
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00051")
        build = run.load_record("OGS-00051", "build", root=artifact_root)
        self.assertEqual(build["opengwasdb_rev"], "a9e8bc825af692cdb5bb7cba39d56d11654fcebe")
        self.assertNotEqual(run.get_opengwasdb_revision(executable=run.get_opengwasdb_executable()), build["opengwasdb_rev"])

        register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(
            (written["build_environment"]["opengwasdb_commit"], written["build_environment"]["opengwasdb_version"]),
            ("a9e8bc825af692cdb5bb7cba39d56d11654fcebe", "0.3.0"),
        )
        self.assertEqual(written["validator"]["version"], "opengwasdb@a9e8bc825af692cdb5bb7cba39d56d11654fcebe")

    def test_a_phase_run_under_one_engine_lists_it_once(self) -> None:
        """`build_environment.engines` names the one engine and every step it ran (#253, #410)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00051")
        planned = [s.name for s in plan(b, artifact_root=artifact_root)]
        # A Dense build writes the Top-Hit Index itself and plans no standalone step (#357).
        self.assertEqual(planned, ["build", "overview", "validate"], "the fixture's phase")

        register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(
            written["build_environment"]["engines"],
            [
                {
                    "opengwasdb_commit": "a9e8bc825af692cdb5bb7cba39d56d11654fcebe",
                    "opengwasdb_version": "0.3.0",
                    "steps": planned,
                }
            ],
        )

    def test_validate_rerun_under_a_newer_engine_records_both_engines(self) -> None:
        """`validate` re-run under another engine of the same format: register records both (#410).

        The single fields keep naming the engine that wrote the Store, so a
        reader of `opengwasdb_commit` reads what it always read; the validator
        is the engine that ran `validate`.
        """
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00051")
        validate_p = paths.record_path("OGS-00051", "validate", root=artifact_root)
        validate = json.loads(validate_p.read_text(encoding="utf-8"))
        validate["opengwasdb_rev"] = "b" * 40
        validate["opengwasdb_version"] = "0.3.3"
        run.write_record_atomically(validate, validate_p)
        build = run.load_record("OGS-00051", "build", root=artifact_root)
        self.assertEqual(build["opengwasdb_rev"], "a9e8bc825af692cdb5bb7cba39d56d11654fcebe")

        register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        environment = written["build_environment"]
        self.assertEqual(
            (environment["opengwasdb_commit"], environment["opengwasdb_version"]),
            ("a9e8bc825af692cdb5bb7cba39d56d11654fcebe", "0.3.0"),
        )
        self.assertEqual(
            environment["engines"],
            [
                {
                    "opengwasdb_commit": "a9e8bc825af692cdb5bb7cba39d56d11654fcebe",
                    "opengwasdb_version": "0.3.0",
                    "steps": ["build", "overview"],
                },
                {"opengwasdb_commit": "b" * 40, "opengwasdb_version": "0.3.3", "steps": ["validate"]},
            ],
        )
        self.assertEqual(written["validator"]["version"], "opengwasdb@" + "b" * 40)
        self.assertEqual(written["status"], "passed", "a second engine is recorded, not warned about")

    def test_written_record_matches_the_documented_register_shape(self) -> None:
        """The written validation.yaml carries exactly the canonical register keys (issue #135).

        The committed-record suite asserts each `stores/OGS-*/validation.yaml`
        against these same constants, so the shape `register` produces and the
        documented format cannot drift apart.
        """
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00051")
        register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(set(written["observed"]), set(register.OBSERVED_FIELDS))
        self.assertEqual(set(written["build_environment"]), set(register.BUILD_ENVIRONMENT_FIELDS))
        self.assertEqual(written["validator"]["name"], register.VALIDATOR_NAME)


HM3_DECLARATION: dict[str, Any] = {
    "name": "hm3",
    "resource_id": "hapmap3-hg38",
    "variant_list": "/refs/hm3.grch38.alid.txt",
    "reference_assembly": "GRCh38",
}


def write_store_files(store_dir: Path, files: dict[str, bytes]) -> int:
    """Write a fixture Store's files and return their size, summed from the bytes written."""
    for relative, content in files.items():
        target = store_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return sum(len(content) for content in files.values())


class TestStoreFacts(unittest.TestCase):
    """`register` records the published Store's size and what its recipe built (#502)."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_store_bytes_is_the_size_of_the_staged_store_it_publishes(self) -> None:
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00061")
        expected = write_store_files(
            paths.partial_store_path("OGS-00061", root=artifact_root),
            {
                "manifest.json": b'{"store_id": "OGS-00061"}',
                "analyses.tsv": b"analysis_id\nana1\nana2\n",
                "data.zarr/beta/c/0/0": bytes(range(256)) * 7,
                "data.zarr/zarr.json": b"{}",
            },
        )

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertEqual(val_data["observed"]["store_bytes"], expected)
        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(written["observed"]["store_bytes"], expected)
        self.assertTrue(paths.store_path("OGS-00061", root=artifact_root).is_dir())

    def test_store_bytes_of_an_already_published_store(self) -> None:
        """Re-registering with nothing staged measures the Store in place."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00062")
        paths.partial_store_path("OGS-00062", root=artifact_root).rmdir()
        expected = write_store_files(
            paths.store_path("OGS-00062", root=artifact_root),
            {"manifest.json": b"{}", "variants.tsv.gz": b"x" * 4097},
        )

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        self.assertEqual(val_data["observed"]["store_bytes"], expected)

    def test_no_store_on_disk_records_null(self) -> None:
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00063")
        paths.partial_store_path("OGS-00063", root=artifact_root).rmdir()

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        self.assertIsNone(val_data["observed"]["store_bytes"])

    def test_a_recipe_with_hm3_and_rho_records_both(self) -> None:
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00064",
            post={"top_hits": True, "rho": True, "overview": True, "validate": True},
            indexed_subsets=[HM3_DECLARATION],
        )
        self.assertIn("rho", [step.name for step in plan(b, artifact_root=artifact_root)])

        observed = register_release(b, registry_root=stores_root, artifact_root=artifact_root)["observed"]

        self.assertIs(observed["has_hm3"], True)
        self.assertIs(observed["has_rho"], True)

    def test_a_recipe_without_hm3_records_false_and_without_rho_records_null(self) -> None:
        """A recipe that builds no Rho Matrix says nothing of one built by hand outside it."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00065")

        observed = register_release(b, registry_root=stores_root, artifact_root=artifact_root)["observed"]

        self.assertIs(observed["has_hm3"], False)
        self.assertIsNone(observed["has_rho"])

    def test_a_recipe_with_clumps_records_has_clumps_and_the_engines_counts(self) -> None:
        """`has_clumps` and the engine's own `n_loci_5e8`/`n_unclumped_5e8` are recorded; none is computed here (#526)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00068",
            post={
                "top_hits": True, "rho": True, "clumps": True,
                "ld_stores": {"EUR": "/ld/EUR"}, "overview": True, "validate": True,
            },
        )
        self.assertIn("clump", [step.name for step in plan(b, artifact_root=artifact_root)])

        observed = register_release(b, registry_root=stores_root, artifact_root=artifact_root)["observed"]

        self.assertIs(observed["has_clumps"], True)
        self.assertEqual((observed["n_loci_5e8"], observed["n_unclumped_5e8"]), (16, 3))

    def test_a_recipe_without_clumps_records_null_not_false(self) -> None:
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00069")

        observed = register_release(b, registry_root=stores_root, artifact_root=artifact_root)["observed"]

        self.assertEqual(
            (observed["has_clumps"], observed["n_loci_5e8"], observed["n_unclumped_5e8"]), (None, None, None)
        )

    def test_clump_facts_failed_missing_and_malformed(self) -> None:
        steps = [Step("clump", [], [], [])]
        self.assertEqual(
            register.clump_facts(steps, {"clump": {"success": False, "exit_code": 1}}),
            {"has_clumps": False, "n_loci_5e8": None, "n_unclumped_5e8": None},
        )
        self.assertIsNone(register.clump_facts(steps, {})["has_clumps"], "a planned step with no record is unknown")
        ok = {"success": True, "exit_code": 0}
        self.assertEqual(
            register.clump_facts(steps, {"clump": {**ok, "stdout": "{}"}}),
            {"has_clumps": True, "n_loci_5e8": None, "n_unclumped_5e8": None},
        )
        self.assertEqual(
            register.clump_facts(steps, {"clump": {**ok, "stdout": '{"n_loci_5e8": null, "n_unclumped_5e8": 7}'}}),
            {"has_clumps": True, "n_loci_5e8": None, "n_unclumped_5e8": 7},
            "the engine prints null loci when it clumped nothing",
        )
        for bad in ('{"n_loci_5e8": "16"}', '{"n_unclumped_5e8": -1}', '{"n_loci_5e8": true}'):
            with self.assertRaises(register.ObservedMeasurementError):
                register.clump_facts(steps, {"clump": {**ok, "stdout": bad}})

    def test_a_completion_phase_reads_its_own_steps(self) -> None:
        """A release completing its own Store reports what its completion phase built (ADR 0037)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00066",
            completion_state="reference_completed",
            command="complete-dense",
            indexed_subsets=[HM3_DECLARATION],
        )
        planned = plan(b, artifact_root=artifact_root)
        completion = [step for step in planned if step.phase == "completion"]
        self.assertIn("completion-indexed-subset-hm3", [step.name for step in completion])

        observed = register.harvest_observed_measurements(
            completion,
            {step.name: run.load_record("OGS-00066", step.name, root=artifact_root) for step in completion},
            b,
            store_dir=None,
        )

        self.assertIs(observed["has_hm3"], True)
        self.assertIsNone(observed["has_rho"])

    def test_format_version_comes_from_info_when_no_step_reported_it(self) -> None:
        """`register` reads `opengwasdb info --format json` on the Store, through `ogstores.store_info` (#512)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00067")
        write_store_files(paths.partial_store_path("OGS-00067", root=artifact_root), {"manifest.json": b"{}"})
        set_build_stdout("OGS-00067", artifact_root, {"n_analyses": 2})
        calls: list[list[str]] = []
        reported = with_format("0.2.3")

        def info(argv: Any) -> subprocess.CompletedProcess[str]:
            if "--fingerprint" not in argv:  # the identity check's own read (#627) is not this one
                calls.append(list(argv))
            return reported(argv)

        with patch.object(store_info_module, "_default_runner", info):
            val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertEqual(val_data["observed"]["format_version"], "0.2.3")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["opengwasdb", "info"])
        self.assertEqual(calls[0][-2:], ["--format", "json"])

    def test_a_step_reported_format_version_wins(self) -> None:
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00068")
        write_store_files(paths.partial_store_path("OGS-00068", root=artifact_root), {"manifest.json": b"{}"})
        set_build_stdout("OGS-00068", artifact_root, {"format_version": "0.2.0"})

        with patch.object(store_info_module, "_default_runner", with_format("0.2.3")):
            val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertEqual(val_data["observed"]["format_version"], "0.2.0")

    def test_a_failing_info_leaves_null_and_records_why(self) -> None:
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00069")
        write_store_files(paths.partial_store_path("OGS-00069", root=artifact_root), {"manifest.json": b"{}"})
        set_build_stdout("OGS-00069", artifact_root, {"n_analyses": 2})

        def info(argv: Any) -> subprocess.CompletedProcess[str]:
            # The format read fails; the identity read (#627) has its fingerprint.
            if "--fingerprint" in argv:
                return engine_info(argv)  # noqa: F821
            return subprocess.CompletedProcess(argv, 2, "", "no such store")

        with patch.object(store_info_module, "_default_runner", info):
            val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertIsNone(val_data["observed"]["format_version"])
        record = run.load_record("OGS-00069", "register", root=artifact_root)
        self.assertIn("no such store", record["format_version_unread"])

    def test_a_missing_store_directory_records_why_the_format_is_null(self) -> None:
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00071")
        paths.partial_store_path("OGS-00071", root=artifact_root).rmdir()
        set_build_stdout("OGS-00071", artifact_root, {"n_analyses": 2})

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        self.assertIsNone(val_data["observed"]["format_version"])
        record = run.load_record("OGS-00071", "register", root=artifact_root)
        self.assertIn("no Store directory", record["format_version_unread"])

    def test_a_failed_read_is_not_a_default(self) -> None:
        b, _, _ = create_test_bundle_and_records(self.td, "OGS-00070")
        steps = [Step("build", [], [], [])]
        unread: list[str] = []

        def info(argv: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, "not json", "")

        with patch.object(store_info_module, "_default_runner", info):
            observed = register.harvest_observed_measurements(
                steps, {}, b, store_dir=self.td, unread=unread
            )

        self.assertIsNone(observed["format_version"])
        self.assertEqual(len(unread), 1)

    def test_a_failed_or_missing_step_record_is_not_a_built_index(self) -> None:
        steps = [Step("indexed-subset-hm3", [], [], []), Step("rho", [], [], [])]
        facts = register.store_facts(
            steps, {"indexed-subset-hm3": {"success": False, "exit_code": 1}}, store_dir=None
        )
        self.assertIs(facts["has_hm3"], False)
        self.assertIsNone(facts["has_rho"], "a planned step with no record is unknown, not absent")
        failed_rho = register.store_facts(steps, {"rho": {"success": False, "exit_code": 1}}, store_dir=None)
        self.assertIs(failed_rho["has_rho"], False, "a recipe's Rho step that failed built none")


# A Hybrid release's post choices: `build-hybrid` builds the top-hit index inline, so
# neither phase schedules a `top-hits` step (plan.POST_DEFAULTS).
HYBRID_POST: dict[str, Any] = {"top_hits": False, "rho": False, "overview": True, "validate": True}


def set_build_stdout(store_id: str, artifact_root: Path, payload: dict[str, Any]) -> None:
    """Replace what the build step's record says the builder printed as its JSON summary."""
    rec_p = paths.record_path(store_id, "build", root=artifact_root)
    rec = json.loads(rec_p.read_text(encoding="utf-8"))
    rec["stdout"] = json.dumps(payload) + "\n"
    run.write_record_atomically(rec, rec_p)


def set_validate_output(store_id: str, artifact_root: Path, stdout: str, stderr: str = "") -> None:
    """Replace what the validate step's record says `opengwasdb validate` printed."""
    rec_p = paths.record_path(store_id, "validate", root=artifact_root)
    rec = json.loads(rec_p.read_text(encoding="utf-8"))
    rec["stdout"] = stdout
    rec["stderr"] = stderr
    run.write_record_atomically(rec, rec_p)


def set_step_stdout(
    store_id: str, step_name: str, artifact_root: Path, payload: dict[str, Any]
) -> None:
    """Replace the stdout JSON a build or complete step's record carries."""
    rec_p = paths.record_path(store_id, step_name, root=artifact_root)
    rec = json.loads(rec_p.read_text(encoding="utf-8"))
    rec["stdout"] = json.dumps(payload) + "\n"
    run.write_record_atomically(rec, rec_p)


#: A Ragged Store Release's post-processing: it has no `overview.html`, so a
#: Ragged plan refuses one, and its top-hit indexes are built inline by BESD.
RAGGED_POST: dict[str, Any] = {"top_hits": True, "rho": False, "overview": False, "validate": True}


class TestRegisterRecordsOnlyThisRun(unittest.TestCase):
    """A Validation Record holds this run's findings and nothing from the one it replaces (#195)."""

    WARNING = (
        "analysis 'GCST003898' stores EAF whose orientation is unverified: "
        "only 120 variants overlap the reference, fewer than 500"
    )

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_stale_record(self, b: Bundle) -> tuple[Bundle, dict[str, Any]]:
        """OGS-00005's committed shape: a previous build's checks, reports and 30 warnings.

        Returns the bundle reloaded, as the workflow loads it, so `register`
        sees the record it is replacing.
        """
        stale = {
            "status": "passed_with_warnings",
            "validated_at": "2026-08-31T20:01:07Z",
            # Migrated to the register shape by #135, so it names the register's validator.
            "validator": {"name": register.VALIDATOR_NAME, "version": "opengwasdb@6ef919e"},
            "checks": {
                "schema": "passed",
                "files": "passed_with_warnings",
                "reader_smoke_test": "passed_with_warnings",
                "effect_scale": "passed",
                "sd_estimation": "passed",
            },
            "reports": {"build_report": "sidecars/build_report.tsv"},
            "warnings": [
                f"GCST{n:06d}: sample_size_kind present in the manifest but missing from "
                "the built store's analyses.tsv"
                for n in range(30)
            ],
            "errors": [],
        }
        (b.root / "validation.yaml").write_text(yaml.safe_dump(stale), encoding="utf-8")
        return bundle.load(b.store_id, registry_root=b.root.parent), stale

    def test_stale_findings_are_not_carried_into_the_new_record(self) -> None:
        """Only the new run's verdict, warning and errors appear; the previous record's are gone."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00052", release_revision=2)
        b, _stale = self.write_stale_record(b)
        set_validate_output(
            b.store_id,
            artifact_root,
            json.dumps({"errors": [], "ok": True, "warnings": [self.WARNING]}) + "\n",
        )

        register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(written["warnings"], [self.WARNING])
        self.assertEqual(written["checks"], {"store": "passed_with_warnings"})
        self.assertNotIn("reports", written)
        self.assertNotIn("acceptance", written, "a previous build's findings are not acceptance evidence")
        self.assertEqual(written["errors"], [])
        self.assertEqual(written["status"], "passed_with_warnings")
        self.assertEqual(written["observed"]["validate_status"], "passed_with_warnings")

    def test_a_clean_validate_records_no_findings(self) -> None:
        """No warning from validate means `passed` with empty findings, not fabricated checks."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00053", release_revision=2)
        b, _stale = self.write_stale_record(b)

        written = register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertEqual(written["checks"], {"store": "passed"})
        self.assertEqual(written["warnings"], [])
        self.assertEqual(written["errors"], [])
        self.assertNotIn("reports", written)
        self.assertEqual(written["status"], "passed")

    def test_an_unreported_format_version_is_recorded_as_null(self) -> None:
        """No step printed a format version, so the record says null rather than "1.0" (#195)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00056")
        rec_p = paths.record_path(b.store_id, "build", root=artifact_root)
        rec = json.loads(rec_p.read_text(encoding="utf-8"))
        rec["stdout"] = json.dumps({"n_variants": 1000, "n_analyses": 2}) + "\n"
        run.write_record_atomically(rec, rec_p)

        written = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

        self.assertIsNone(written["observed"]["format_version"])

    def test_a_validate_record_without_a_json_verdict_is_refused(self) -> None:
        """Text output is not searched for the word `warning`; register fails and writes nothing."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00054")
        b, stale = self.write_stale_record(b)
        set_validate_output(b.store_id, artifact_root, "valid\n", f"warning: {self.WARNING}\n")

        with self.assertRaises(register.ValidateVerdictError) as ctx:
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertIn("--format json", str(ctx.exception))
        self.assertEqual(
            yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8")),
            stale,
        )
        self.assertFalse(paths.record_path(b.store_id, "register", root=artifact_root).exists())


CANDIDATE_RECORD: dict[str, Any] = {
    "status": "passed_with_warnings",
    "validated_at": "2026-09-30T00:25:26Z",
    "validator": {"name": "resources/generators/gwas-catalog-eur-hybrid/generate_candidate.py", "version": None},
    "observed": {"format_version": None, "validate_status": None},
    "checks": {"schema": "passed", "files": "passed", "ancestry": "passed_with_warnings", "sd_estimation": "passed_with_warnings"},
    "reports": {"ancestry": "sidecars/ancestry.tsv", "sd_estimation": "sidecars/sd_estimation.tsv"},
    # OGS-00011's generator also writes this top-level block of Phase B evidence.
    "reference_overlap": {
        "low_overlap_threshold": 0.05,
        "included_measured": 3317,
        "ancestry_low_overlap_analyses": ["GCST003898", "GCST005898"],
    },
    # And its shared-Store MAF-filtered admission summary (issue #203).
    "store_composition": {
        "require_maf_filtered": True,
        "maf_floor": "0.005",
        "unfiltered_included": 0,
        "unfiltered_included_off_reference_rows": 0,
        "unfiltered_routed": 148,
        "unfiltered_routed_off_reference_rows": 176733851,
    },
    "warnings": [
        "1162 Analysis/Analyses excluded by ancestry policy (unassigned, non-target, or orientation failure); see sidecars/exclusions.tsv",
        "173 included Analysis/Analyses have a high-dispersion SD estimate; see sidecars/sd_estimation.tsv",
    ],
    "errors": [],
}


def validate_record(stdout: str, exit_code: int = 0, success: bool | None = None) -> dict[str, Any]:
    """A validate step record as run.py writes it, with what the CLI printed."""
    return {
        "step": "validate",
        "exit_code": exit_code,
        "success": (exit_code == 0) if success is None else success,
        "stdout": stdout,
        "stderr": "",
        "record_path": "/artifacts/OGS-00063/records/validate.json",
    }


def verdict_json(ok: Any, errors: Any, warnings: Any, **extra: Any) -> str:
    """What `opengwasdb validate --format json` prints: one sorted object and a newline."""
    return json.dumps({"ok": ok, "errors": errors, "warnings": warnings, **extra}, sort_keys=True) + "\n"


class TestValidateVerdictContract(unittest.TestCase):
    """`validate_verdict` accepts exactly the pinned CLI's JSON contract and nothing else (#195)."""

    def test_passing_warning_and_failing_verdicts(self) -> None:
        cases = {
            "passing": (validate_record(verdict_json(True, [], [])), ("passed", [], [])),
            "warning": (
                validate_record(verdict_json(True, [], ["EAF orientation unverified"])),
                ("passed_with_warnings", ["EAF orientation unverified"], []),
            ),
            "failing": (
                validate_record(verdict_json(False, ["tabix cannot fetch 23:1:A:G"], ["w"]), exit_code=1),
                ("failed", ["w"], ["tabix cannot fetch 23:1:A:G"]),
            ),
        }
        for name, (record, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(register.validate_verdict(record), expected)

    def test_no_validate_step_is_not_run(self) -> None:
        self.assertEqual(register.validate_verdict(None), ("not_run", [], []))

    def test_malformed_output_is_refused(self) -> None:
        one = verdict_json(True, [], []).strip()
        cases = {
            "text output": "valid\n",
            "empty output": "",
            "two objects": one + "\n" + one + "\n",
            "object then text": one + "\nvalid\n",
            "text then object": "valid\n" + one + "\n",
            "a JSON array": "[]\n",
            "missing warnings": json.dumps({"ok": True, "errors": []}) + "\n",
            "an extra key": verdict_json(True, [], [], format_version="0.1.0"),
            "ok as a string": verdict_json("true", [], []),
            "ok as a number": verdict_json(1, [], []),
            "errors as a string": verdict_json(True, "", []),
            "warnings as a dict": verdict_json(True, [], {}),
            "a non-string warning": verdict_json(True, [], [1]),
            "a null error": verdict_json(False, [None], [], ),
        }
        for name, stdout in cases.items():
            with self.subTest(name):
                exit_code = 1 if name == "a null error" else 0
                with self.assertRaises(register.ValidateVerdictError):
                    register.validate_verdict(validate_record(stdout, exit_code=exit_code))

    def test_contradictory_records_are_refused(self) -> None:
        cases = {
            "ok with an error": validate_record(verdict_json(True, ["fatal"], [])),
            "not ok without an error": validate_record(verdict_json(False, [], []), exit_code=1),
            "ok but exit 1": validate_record(verdict_json(True, [], []), exit_code=1, success=False),
            "not ok but exit 0": validate_record(verdict_json(False, ["fatal"], []), exit_code=0, success=False),
            "ok but not a success": validate_record(verdict_json(True, [], []), exit_code=0, success=False),
            "not ok but a success": validate_record(verdict_json(False, ["fatal"], []), exit_code=1, success=True),
        }
        for name, record in cases.items():
            with self.subTest(name):
                with self.assertRaises(register.ValidateVerdictError):
                    register.validate_verdict(record)


    def test_record_fields_of_the_wrong_type_are_refused(self) -> None:
        """exit_code must be an int (not a bool or float) and success a bool, as run.py writes them."""
        ok = verdict_json(True, [], [])
        failed = verdict_json(False, ["fatal"], [])
        cases = {
            "exit_code false": dict(validate_record(ok), exit_code=False),
            "exit_code true": dict(validate_record(failed, exit_code=1), exit_code=True),
            "exit_code 0.0": dict(validate_record(ok), exit_code=0.0),
            "exit_code 1.0": dict(validate_record(failed, exit_code=1), exit_code=1.0),
            "exit_code '0'": dict(validate_record(ok), exit_code="0"),
            "exit_code missing": {k: v for k, v in validate_record(ok).items() if k != "exit_code"},
            "success 1": dict(validate_record(ok), success=1),
            "success 0": dict(validate_record(failed, exit_code=1), success=0),
            "success missing": {k: v for k, v in validate_record(ok).items() if k != "success"},
            "stdout bytes": dict(validate_record(ok), stdout=ok.encode()),
        }
        for name, record in cases.items():
            with self.subTest(name):
                with self.assertRaises(register.ValidateVerdictError):
                    register.validate_verdict(record)


def finding(severity: str, message: str, rule: str = "associations.se_range", target: str = "release") -> dict[str, Any]:
    """One item of `findings`, as opengwasdb v0.6.0's `Finding.as_dict` prints it (#378)."""
    return {"rule": rule, "severity": severity, "target": target, "message": message}


SKIP = finding("skip", "no alias table", rule="sqlite.variant_aliases")


class TestValidateVerdictWithFindings(unittest.TestCase):
    """`validate --format json` from opengwasdb v0.6.0 adds `findings` (#378, ADR 0074 there).

    `validate_verdict` reads either shape: the three keys an older engine
    prints, or those three and `findings`. When `findings` is present its items
    are checked, and `errors` and `warnings` must be exactly its error and
    warning messages, in order, because the CLI builds all three from one
    record list. A skip is reported, never a verdict.
    """

    def test_a_verdict_with_findings_is_read_from_ok_errors_and_warnings(self) -> None:
        error, warning = finding("error", "tabix cannot fetch 23:1:A:G"), finding("warning", "EAF orientation unverified")
        cases = {
            "passing, with a skip": (verdict_json(True, [], [], findings=[SKIP]), 0, ("passed", [], [])),
            "passing, nothing recorded": (verdict_json(True, [], [], findings=[]), 0, ("passed", [], [])),
            "warning beside a skip": (
                verdict_json(True, [], [warning["message"]], findings=[warning, SKIP]),
                0,
                ("passed_with_warnings", [warning["message"]], []),
            ),
            "failing": (
                verdict_json(False, [error["message"]], [warning["message"]], findings=[error, SKIP, warning]),
                1,
                ("failed", [warning["message"]], [error["message"]]),
            ),
        }
        for name, (stdout, exit_code, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(register.validate_verdict(validate_record(stdout, exit_code=exit_code)), expected)

    def test_a_malformed_findings_list_is_refused(self) -> None:
        def with_findings(findings: Any) -> str:
            return verdict_json(True, [], [], findings=findings)

        cases = {
            "findings null": with_findings(None),
            "findings an object": with_findings({}),
            "an item that is a string": with_findings(["no alias table"]),
            "an item with an extra key": with_findings([dict(SKIP, reasons=["no alias table"])]),
            "an item missing its target": with_findings([{k: v for k, v in SKIP.items() if k != "target"}]),
            "a null target": with_findings([dict(SKIP, target=None)]),
            "an empty target": with_findings([dict(SKIP, target="")]),
            "an empty rule": with_findings([dict(SKIP, rule="")]),
            "a numeric message": with_findings([dict(SKIP, message=3)]),
            "an unknown severity": with_findings([dict(SKIP, severity="info")]),
            "an upper-case severity": with_findings([dict(SKIP, severity="SKIP")]),
        }
        for name, stdout in cases.items():
            with self.subTest(name):
                with self.assertRaises(register.ValidateVerdictError):
                    register.validate_verdict(validate_record(stdout))

    def test_findings_that_disagree_with_errors_or_warnings_are_refused(self) -> None:
        e1, e2 = finding("error", "fatal one"), finding("error", "fatal two")
        w1, w2 = finding("warning", "warn one"), finding("warning", "warn two")
        cases = {
            "an error finding errors omits": (verdict_json(True, [], [], findings=[e1]), 0),
            "an error errors names and findings do not": (verdict_json(False, ["fatal one"], [], findings=[]), 1),
            "errors in another order": (verdict_json(False, ["fatal two", "fatal one"], [], findings=[e1, e2]), 1),
            "a warning finding warnings omits": (verdict_json(True, [], [], findings=[w1]), 0),
            "warnings in another order": (verdict_json(True, [], ["warn two", "warn one"], findings=[w1, w2]), 0),
            "a skip reported as a warning": (verdict_json(True, [], [SKIP["message"]], findings=[SKIP]), 0),
            "a warning reported as an error": (verdict_json(False, ["warn one"], [], findings=[w1]), 1),
        }
        for name, (stdout, exit_code) in cases.items():
            with self.subTest(name):
                with self.assertRaises(register.ValidateVerdictError):
                    register.validate_verdict(validate_record(stdout, exit_code=exit_code))


class TestRegisterRefusesAContradictoryVerdict(unittest.TestCase):
    """A contradictory validate record stops registration before anything is written (#195)."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_ok_with_errors_is_not_registered_as_passed(self) -> None:
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00063")
        set_validate_output(b.store_id, artifact_root, verdict_json(True, ["fatal"], []))

        with self.assertRaises(register.ValidateVerdictError):
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertFalse((b.root / "validation.yaml").exists())
        self.assertFalse(paths.store_path(b.store_id, root=artifact_root).exists())
        self.assertFalse(paths.record_path(b.store_id, "register", root=artifact_root).exists())


class TestRegisterKeepsPhaseBAcceptanceApart(unittest.TestCase):
    """Phase B acceptance evidence is kept in its own dated block, never in the run's findings (#195)."""

    COMMIT = "1" * 40

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def register_over(self, store_id: str, previous: dict[str, Any], validate_warnings: list[str]) -> dict[str, Any]:
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, store_id)
        (b.root / "validation.yaml").write_text(yaml.safe_dump(previous), encoding="utf-8")
        b = bundle.load(store_id, registry_root=stores_root)
        set_validate_output(
            store_id,
            artifact_root,
            json.dumps({"errors": [], "ok": True, "warnings": validate_warnings}) + "\n",
        )
        register_release(
            b,
            registry_root=stores_root,
            artifact_root=artifact_root,
            publish=False,
            acceptance_commit=self.COMMIT,
        )
        return yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))

    def test_candidate_evidence_appears_only_under_acceptance(self) -> None:
        """A candidate's checks, warnings and reports move verbatim into `acceptance`, dated."""
        written = self.register_over("OGS-00057", CANDIDATE_RECORD, [])

        self.assertEqual(
            written["acceptance"],
            {
                "recorded_at": CANDIDATE_RECORD["validated_at"],
                "commit": self.COMMIT,
                "checks": CANDIDATE_RECORD["checks"],
                "warnings": CANDIDATE_RECORD["warnings"],
                "reports": CANDIDATE_RECORD["reports"],
                "reference_overlap": CANDIDATE_RECORD["reference_overlap"],
                "store_composition": CANDIDATE_RECORD["store_composition"],
            },
        )
        self.assertNotIn("reference_overlap", written, "Phase B evidence stays inside the block")
        self.assertNotIn(
            "store_composition", written, "Phase B evidence stays inside the block"
        )
        for warning in CANDIDATE_RECORD["warnings"]:
            self.assertNotIn(warning, written["warnings"])
        self.assertEqual(written["warnings"], [])
        self.assertEqual(written["checks"], {"store": "passed"})
        self.assertEqual(written["status"], "passed", "Phase B's passed_with_warnings must not feed the verdict")
        self.assertNotIn("reports", written)

    def test_any_kind_of_generator_evidence_survives_registration(self) -> None:
        """`register` names no generator block: a new kind of evidence is carried as it is (#250)."""
        novel = {"novel_evidence": {"measured": 3, "notes": ["new kind of check"]}}
        dbgap_shaped = {
            "acceptance": {"human_acceptance": "pending", "membership_frozen": True},
        }
        generator_run = {"build_environment": {"repo_commit": "0" * 40}}
        written = self.register_over(
            "OGS-00061", {**CANDIDATE_RECORD, **novel, **dbgap_shaped, **generator_run}, []
        )

        self.assertEqual(written["acceptance"]["novel_evidence"], novel["novel_evidence"])
        self.assertEqual(written["acceptance"]["acceptance"], dbgap_shaped["acceptance"])
        self.assertNotIn("novel_evidence", written, "generator evidence stays inside the block")
        for envelope in ("status", "validated_at", "validator", "build_environment", "observed", "errors"):
            self.assertNotIn(envelope, written["acceptance"])

    def test_the_resolvers_engine_survives_acceptance(self) -> None:
        """The candidate's resolver commit is kept, as `resolver_engine`, not dropped with its run (#253)."""
        resolver_run = {"build_environment": {"opengwasdb_commit": "a9e8bc825af692cdb5bb7cba39d56d11654fcebe", "opengwasdb_version": "0.3.0"}}
        written = self.register_over("OGS-00061", {**CANDIDATE_RECORD, **resolver_run}, [])

        self.assertEqual(
            written["acceptance"]["resolver_engine"],
            {"opengwasdb_commit": "a9e8bc825af692cdb5bb7cba39d56d11654fcebe", "opengwasdb_version": "0.3.0"},
        )
        self.assertEqual(written["warnings"], [], "built with the engine that resolved it: nothing to report")
        self.assertNotIn("build_environment", written["acceptance"])

    def test_a_build_under_another_engine_than_resolved_it_is_reported(self) -> None:
        """The steps ran `a9e8bc8…`; the Analyses were resolved by `e…e`: a warning names both (#253)."""
        resolver_run = {"build_environment": {"opengwasdb_commit": "e" * 40, "opengwasdb_version": "0.2.9"}}
        written = self.register_over("OGS-00061", {**CANDIDATE_RECORD, **resolver_run}, [])

        self.assertEqual(len(written["warnings"]), 1, written["warnings"])
        self.assertIn("e" * 40, written["warnings"][0])
        self.assertIn("a9e8bc825af692cdb5bb7cba39d56d11654fcebe", written["warnings"][0])
        self.assertEqual(written["status"], "passed_with_warnings")
        self.assertEqual(written["checks"], {"store": "passed"}, "validate's own verdict is unchanged")

    def test_a_candidate_block_named_like_the_dating_is_refused(self) -> None:
        """Carrying it would overwrite the date or commit the block is tied to."""
        for name in ("recorded_at", "commit"):
            with self.subTest(name=name), self.assertRaises(register.RegisterError):
                self.register_over("OGS-00061", {**CANDIDATE_RECORD, name: "from the generator"}, [])

    def test_acceptance_never_mixes_with_this_runs_warnings(self) -> None:
        """With validate warnings too, each list holds only its own source's warnings."""
        run_warning = "analysis 'GCST003898' stores EAF whose orientation is unverified"
        written = self.register_over("OGS-00058", CANDIDATE_RECORD, [run_warning])

        self.assertEqual(written["warnings"], [run_warning])
        self.assertEqual(written["acceptance"]["warnings"], CANDIDATE_RECORD["warnings"])
        self.assertEqual(written["status"], "passed_with_warnings")

    def test_reregistration_carries_the_acceptance_block_verbatim(self) -> None:
        """A register-written record's `acceptance` describes the same accepted bundle, so it is kept."""
        first = self.register_over("OGS-00059", CANDIDATE_RECORD, ["first run's warning"])
        second = self.register_over("OGS-00059", first, [])

        self.assertEqual(second["acceptance"], first["acceptance"])
        self.assertEqual(second["warnings"], [])

    def test_a_register_record_without_acceptance_gives_none(self) -> None:
        """A migrated record mixes Phase B and old build findings; nothing is extracted from it."""
        legacy = {
            "status": "passed_with_warnings",
            "validator": {"name": register.VALIDATOR_NAME, "version": "opengwasdb@6ef919e"},
            "checks": {"schema": "passed", "files": "passed_with_warnings", "sd_estimation": "passed"},
            "warnings": ["GCST002047: sample_size_kind present in the manifest but missing from the built store's analyses.tsv"],
        }
        written = self.register_over("OGS-00060", legacy, [])
        self.assertNotIn("acceptance", written)


class TestForcedRegistration(unittest.TestCase):
    """A forced registration archives the replaced release and says where (#195)."""

    STAMP = "20261007T090000Z"

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def published(self, store_id: str) -> tuple[Bundle, Path, Path, bytes]:
        """A bundle whose release is published, with a new build staged beside it under a fresh release_id (#627)."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, store_id, release_revision=2)
        store_p = paths.store_path(store_id, root=artifact_root)
        store_p.mkdir()
        (store_p / "version.txt").write_text("old", encoding="utf-8")
        built_as(store_p, store_id)
        (paths.partial_store_path(store_id, root=artifact_root) / "version.txt").write_text("new", encoding="utf-8")
        old_record = yaml.safe_dump({"status": "passed", "validator": {"name": register.VALIDATOR_NAME}})
        (b.root / "validation.yaml").write_text(old_record, encoding="utf-8")
        return bundle.load(store_id, registry_root=stores_root), stores_root, artifact_root, old_record.encode()

    def test_forced_registration_archives_the_replaced_release(self) -> None:
        b, stores_root, artifact_root, old_record = self.published("OGS-00061")
        snapshot = paths.force_snapshot_path(b.store_id, self.STAMP, root=artifact_root)
        snapshot.mkdir()
        (snapshot / "build.json").write_text("old build record", encoding="utf-8")

        written = register_release(b, registry_root=stores_root, artifact_root=artifact_root, force=True)

        archive = paths.replaced_dir(b.store_id, self.STAMP, root=artifact_root)
        store_p = paths.store_path(b.store_id, root=artifact_root)
        self.assertEqual((store_p / "version.txt").read_text(), "new")
        self.assertEqual((archive / "store.opengwasdb" / "version.txt").read_text(), "old")
        self.assertEqual((archive / "records" / "build.json").read_text(), "old build record")
        self.assertEqual((archive / "validation.yaml").read_bytes(), old_record)
        self.assertFalse(snapshot.exists())
        self.assertEqual(written["replaced"]["archive"], str(archive))
        register_rec = json.loads(paths.record_path(b.store_id, "register", root=artifact_root).read_text())
        self.assertEqual(register_rec["replaced_archive"], str(archive))

    def test_unforced_registration_over_a_published_store_is_refused(self) -> None:
        b, stores_root, artifact_root, old_record = self.published("OGS-00062")

        with self.assertRaises(run.StoreExistsError):
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertEqual((b.root / "validation.yaml").read_bytes(), old_record)
        self.assertEqual((paths.store_path(b.store_id, root=artifact_root) / "version.txt").read_text(), "old")
        self.assertFalse((paths.store_dir(b.store_id, root=artifact_root) / "replaced").exists())


KILL_REGISTER_SCRIPT = ENGINE_INFO_SOURCE + """
import sys
from ogstores import bundle, register, store_info
store_info._default_runner = engine_info
stores_root, artifact_root, store_id, force, phase = sys.argv[1:6]
b = bundle.load(store_id, registry_root=stores_root)
register.register_release(b, registry_root=stores_root, artifact_root=artifact_root, force=force == "1", phase=phase)
"""


class TestPublicationTransaction(unittest.TestCase):
    """A publication killed or failing at any boundary is finished by the next run (#195)."""

    STAMP = "20261007T090000Z"
    # The boundaries only one kind of replacement crosses: a forced run
    # archives the Store it replaces, and a completion phase deletes it (#309).
    # Both cross every other boundary, so one added to the code is killed in
    # both kinds until it is named here, and fails in the kind that never
    # reaches it.
    ARCHIVE_ONLY: frozenset[str] = frozenset({"old-store-archived"})
    DELETE_ONLY: frozenset[str] = frozenset({"old-store-deleting", "old-store-deleted"})

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def replacements_crossing(self, boundary: str) -> list[bool]:
        """Each kind of replacement that crosses `boundary`, as `completion`: forced (False) or completion phase (True)."""
        return [
            completion
            for completion in (False, True)
            if boundary not in (self.ARCHIVE_ONLY if completion else self.DELETE_ONLY)
        ]

    def staged_replacement(self, store_id: str, completion: bool = False) -> tuple[Bundle, Path, Path, bytes]:
        """A published release, a validated replacement staged beside it, and the forced run's snapshot.

        With `completion`, the release completes its own Store instead: its
        build phase has published the Observed-Only Store, arrays and all, and
        its completion phase has staged the completed one, with no snapshot
        (ADR 0037).
        """
        if completion:
            b, stores_root, artifact_root = create_test_bundle_and_records(
                self.td / store_id,
                store_id,
                completion_state="reference_completed",
                command="complete-dense",
                options={"ld-panel": "/data/ld", "ancestry": "EUR"},
            )
            partial_p = paths.partial_store_path(store_id, root=artifact_root)
            (partial_p / "version.txt").write_text("old", encoding="utf-8")
            (partial_p / "z" / "c").mkdir(parents=True)
            (partial_p / "z" / "c" / "0.0").write_bytes(b"old chunk")
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)
            partial_p.mkdir()
            (partial_p / "version.txt").write_text("new", encoding="utf-8")
            return bundle.load(store_id, registry_root=stores_root), stores_root, artifact_root, (b.root / "validation.yaml").read_bytes()
        # The forced rebuild changes the content, so it takes a fresh release_id (#627).
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td / store_id, store_id, release_revision=2)
        store_p = paths.store_path(store_id, root=artifact_root)
        store_p.mkdir()
        (store_p / "version.txt").write_text("old", encoding="utf-8")
        built_as(store_p, store_id)
        (paths.partial_store_path(store_id, root=artifact_root) / "version.txt").write_text("new", encoding="utf-8")
        old_record = yaml.safe_dump({"status": "passed", "validator": {"name": register.VALIDATOR_NAME}})
        (b.root / "validation.yaml").write_text(old_record, encoding="utf-8")
        snapshot = paths.force_snapshot_path(store_id, self.STAMP, root=artifact_root)
        snapshot.mkdir()
        (snapshot / "build.json").write_text("old build record", encoding="utf-8")
        return bundle.load(store_id, registry_root=stores_root), stores_root, artifact_root, old_record.encode()

    def assert_replaced(self, b: Bundle, artifact_root: Path, old_record: bytes, completion: bool = False) -> None:
        """The new release is published, the old one archived whole, and nothing is left pending.

        With `completion`, the old Store is deleted instead: its archive holds
        its register record, its Validation Record and the Observed-View
        Check's verdict, and no arrays (#309).
        """
        sid = b.store_id
        self.assertEqual((paths.store_path(sid, root=artifact_root) / "version.txt").read_text(), "new")
        if completion:
            archives = sorted((paths.store_dir(sid, root=artifact_root) / "replaced").iterdir())
            self.assertEqual(len(archives), 1, archives)
            archive = archives[0]
            self.assertEqual(sorted(p.name for p in archive.iterdir()), ["records", "validation.yaml"])
            kept = sorted(["register.json", f"{OBSERVED_VIEW_CHECK_STEP}.json"])
            self.assertEqual(sorted(p.name for p in (archive / "records").iterdir()), kept)
            for name in kept:
                record = paths.records_dir(sid, root=artifact_root) / name
                self.assertEqual((archive / "records" / name).read_bytes(), record.read_bytes(), name)
        else:
            archive = paths.replaced_dir(sid, self.STAMP, root=artifact_root)
            self.assertEqual((archive / "store.opengwasdb" / "version.txt").read_text(), "old")
            self.assertEqual((archive / "records" / "build.json").read_text(), "old build record")
        self.assertEqual((archive / "validation.yaml").read_bytes(), old_record)
        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(written["replaced"]["archive"], str(archive))
        self.assertEqual(written["status"], "passed")
        register_step = "completion-register" if completion else "register"
        register_rec = json.loads(paths.record_path(sid, register_step, root=artifact_root).read_text())
        self.assertEqual(register_rec["replaced_archive"], str(archive))
        for leftover in (
            paths.publication_marker(sid, root=artifact_root),
            paths.force_snapshot_path(sid, self.STAMP, root=artifact_root),
            paths.backup_store_path(sid, root=artifact_root),
            paths.partial_store_path(sid, root=artifact_root),
        ):
            self.assertFalse(leftover.exists(), leftover)

    def kill_register_at(
        self, boundary: str, b: Bundle, stores_root: Path, artifact_root: Path, force: bool = True, completion: bool = False
    ) -> int:
        """Register `b`, or its completion phase with `completion`, killed at `boundary`."""
        env = dict(os.environ)
        env[run.KILL_AT_ENV] = boundary
        phase = "completion" if completion else "build"
        return subprocess.run(
            [sys.executable, "-c", KILL_REGISTER_SCRIPT, str(stores_root), str(artifact_root), b.store_id, "1" if force else "0", phase],
            env=env,
            capture_output=True,
            text=True,
        ).returncode

    def test_a_kill_after_the_marker_is_completed_by_the_next_run(self) -> None:
        """At every boundary from the marker on, a SIGKILL-like exit is finished by its operator's recovery.

        A forced replacement, which archives the old Store, and a completion
        phase's, which deletes it (#309), are each killed at every boundary
        they cross. Both are corrected rebuilds (`release_revision`), so their
        operator finishes them (`BY_OPERATOR`, #627). The recovery after the
        one that finishes finds nothing to do.
        """
        self.assertLessEqual(self.ARCHIVE_ONLY | self.DELETE_ONLY, set(register.PUBLICATION_BOUNDARIES))
        for boundary in register.PUBLICATION_BOUNDARIES[1:]:
            for completion in self.replacements_crossing(boundary):
                with self.subTest(boundary=boundary, completion=completion):
                    index = register.PUBLICATION_BOUNDARIES.index(boundary)
                    b, stores_root, artifact_root, old_record = self.staged_replacement(
                        f"OGS-{(600 if completion else 100) + index:05d}", completion
                    )
                    killed = self.kill_register_at(
                        boundary, b, stores_root, artifact_root, force=not completion, completion=completion
                    )
                    self.assertEqual(killed, 137)
                    if boundary != "marker-removed":
                        self.assertTrue(paths.publication_marker(b.store_id, root=artifact_root).exists())
                    if boundary == "old-store-deleting":
                        # Killed mid-deletion: the old Store is half gone.
                        (half_deleted,) = (paths.store_dir(b.store_id, root=artifact_root) / "replaced").glob("*/*")
                        left = sorted(p.name for p in half_deleted.iterdir() if p.name != ENGINE_STUB_FILE)
                        self.assertEqual(left, ["z"])

                    register.complete_publication(b.store_id, artifact_root, by=register.BY_OPERATOR)

                    self.assert_replaced(b, artifact_root, old_record, completion)
                    self.assertIsNone(register.complete_publication(b.store_id, artifact_root, by=register.BY_OPERATOR))

    def test_a_raise_at_any_boundary_is_completed(self) -> None:
        """An exception at every boundary from the marker on leaves a state complete_publication finishes."""
        for boundary in register.PUBLICATION_BOUNDARIES[1:-1]:
            for completion in self.replacements_crossing(boundary):
                with self.subTest(boundary=boundary, completion=completion):
                    index = register.PUBLICATION_BOUNDARIES.index(boundary)
                    b, stores_root, artifact_root, old_record = self.staged_replacement(
                        f"OGS-{(700 if completion else 200) + index:05d}", completion
                    )

                    def fail_at(name: str, _boundary: str = boundary) -> None:
                        if name == _boundary:
                            raise OSError(f"injected failure at {name}")

                    with patch.object(run, "fault_boundary", side_effect=fail_at):
                        with self.assertRaises(OSError):
                            register_release(
                                b,
                                registry_root=stores_root,
                                artifact_root=artifact_root,
                                force=not completion,
                                phase="completion" if completion else "build",
                            )
                    self.assertTrue(paths.publication_marker(b.store_id, root=artifact_root).exists())

                    register.complete_publication(b.store_id, artifact_root, by=register.BY_OPERATOR)

                    self.assert_replaced(b, artifact_root, old_record, completion)

    def test_a_kill_before_the_marker_leaves_the_old_release_and_its_snapshot(self) -> None:
        """Before the marker nothing is published: the old Store and record stand, and the snapshot blocks."""
        b, stores_root, artifact_root, old_record = self.staged_replacement("OGS-00300")
        self.assertEqual(self.kill_register_at("publication-started", b, stores_root, artifact_root), 137)

        self.assertIsNone(register.complete_publication(b.store_id, artifact_root, by=register.BY_OPERATOR))
        self.assertEqual((paths.store_path(b.store_id, root=artifact_root) / "version.txt").read_text(), "old")
        self.assertEqual((b.root / "validation.yaml").read_bytes(), old_record)
        self.assertFalse(paths.replaced_dir(b.store_id, self.STAMP, root=artifact_root).exists())
        with self.assertRaises(run.ForceSnapshotPendingError):
            run.refuse_pending_force_snapshots([(artifact_root, b.store_id)])

    def test_a_first_publication_killed_mid_way_is_completed(self) -> None:
        """A new release killed between its marker and its record is published by the next run."""
        for boundary in ("marker-written", "store-published", "record-written"):
            with self.subTest(boundary=boundary):
                store_id = f"OGS-{400 + ('marker-written', 'store-published', 'record-written').index(boundary):05d}"
                b, stores_root, artifact_root = create_test_bundle_and_records(self.td / store_id, store_id)
                (paths.partial_store_path(store_id, root=artifact_root) / "version.txt").write_text("new")
                self.assertEqual(self.kill_register_at(boundary, b, stores_root, artifact_root, force=False), 137)

                register.complete_publication(store_id, artifact_root)

                self.assertEqual((paths.store_path(store_id, root=artifact_root) / "version.txt").read_text(), "new")
                self.assertNotIn("replaced", yaml.safe_load((b.root / "validation.yaml").read_text()))
                self.assertTrue(paths.record_path(store_id, "register", root=artifact_root).is_file())
                self.assertFalse(paths.publication_marker(store_id, root=artifact_root).exists())
                self.assertFalse(paths.partial_store_path(store_id, root=artifact_root).exists())

    def test_under_the_entry_point_the_marker_outlives_the_register_job(self) -> None:
        """finalize=False: everything is published and written, and the marker is left for the entry point."""
        for completion in (False, True):
            with self.subTest(completion=completion):
                b, stores_root, artifact_root, old_record = self.staged_replacement(
                    "OGS-00505" if completion else "OGS-00502", completion
                )

                register_release(
                    b,
                    registry_root=stores_root,
                    artifact_root=artifact_root,
                    force=not completion,
                    finalize=False,
                    phase="completion" if completion else "build",
                )

                marker = paths.publication_marker(b.store_id, root=artifact_root)
                self.assertTrue(marker.exists())
                register.complete_publication(b.store_id, artifact_root, finalize=False, by=register.BY_OWN_RUN)
                self.assertTrue(marker.exists(), "completing again without finalize keeps the marker")
                register.remove_publication_marker(b.store_id, artifact_root)
                self.assert_replaced(b, artifact_root, old_record, completion)

    def test_completing_an_already_written_publication_leaves_its_files_untouched(self) -> None:
        """A second `complete_publication` writes neither file: their mtimes stay put (#303).

        The entry point finishes a release's deferred publication after
        Snakemake's last job, and that pass rewrites `validation.yaml` and
        `records/register.json`. Bumping their mtimes makes the record look
        newer than the job that consumed it, so the next run reschedules that
        job, and #195 then refuses a run over an already published Store. The
        bytes are already there; writing them again buys nothing.
        """
        b, stores_root, artifact_root, _ = self.staged_replacement("OGS-00503")
        register_release(b, registry_root=stores_root, artifact_root=artifact_root, force=True, finalize=False)

        validation_p = b.root / "validation.yaml"
        register_p = paths.record_path(b.store_id, "register", root=artifact_root)
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in (validation_p, register_p)}

        # The marker still stands, so this is the entry point's pass after the
        # register job, made again on a publication that is already written.
        register.complete_publication(b.store_id, artifact_root, finalize=False, by=register.BY_OWN_RUN)

        for p, (mtime, payload) in before.items():
            self.assertEqual(p.read_bytes(), payload, f"{p.name} holds different bytes")
            self.assertEqual(p.stat().st_mtime_ns, mtime, f"{p.name} was rewritten by an identical write")

    def test_an_impossible_state_is_raised_and_the_marker_kept(self) -> None:
        b, stores_root, artifact_root, _ = self.staged_replacement("OGS-00500")
        self.assertEqual(self.kill_register_at("store-set-aside", b, stores_root, artifact_root), 137)
        shutil.rmtree(paths.partial_store_path(b.store_id, root=artifact_root))

        with self.assertRaises(register.PublicationError):
            register.complete_publication(b.store_id, artifact_root, by=register.BY_OPERATOR)
        self.assertTrue(paths.publication_marker(b.store_id, root=artifact_root).exists())
        self.assertTrue(paths.backup_store_path(b.store_id, root=artifact_root).exists())

    def test_register_refuses_while_a_publication_is_pending(self) -> None:
        b, stores_root, artifact_root, _ = self.staged_replacement("OGS-00501")
        self.assertEqual(self.kill_register_at("store-published", b, stores_root, artifact_root), 137)

        with self.assertRaises(run.PublicationPendingError):
            register_release(b, registry_root=stores_root, artifact_root=artifact_root, force=True)


class TestCompletionPhaseRegistration(unittest.TestCase):
    """A release that completes its own Store publishes it twice under one id (ADR 0037).

    The completion phase's register replaces the Observed-Only Store its build
    phase published. It needs no `force` and takes no records snapshot. It
    deletes the replaced Store, and archives its register record, its
    Validation Record and the Observed-View Check's verdict under a
    `replaced/<stamp>/` of its own (#309).
    """

    STORE_ID = "OGS-00071"
    STAMP = "20261021T120000Z"

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def built_and_completed(self, td: Path | None = None) -> tuple[Bundle, Path, Path]:
        """Every step record of both phases, with the completed Store staged and nothing published."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            td or self.td,
            self.STORE_ID,
            completion_state="reference_completed",
            command="complete-dense",
            options={"ld-panel": "/data/ld", "ancestry": "EUR"},
        )
        return b, stores_root, artifact_root

    def publish_build_phase(self, b: Bundle, stores_root: Path, artifact_root: Path) -> bytes:
        """The build phase's register publishes the Observed-Only Store; then completion stages its own."""
        partial = paths.partial_store_path(b.store_id, root=artifact_root)
        (partial / "version.txt").write_text("observed", encoding="utf-8")
        (partial / "z" / "c").mkdir(parents=True)
        (partial / "z" / "c" / "0.0").write_bytes(b"observed chunk")
        register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        partial.mkdir()
        (partial / "version.txt").write_text("completed", encoding="utf-8")
        return (b.root / "validation.yaml").read_bytes()

    def test_the_completion_phase_replaces_the_store_without_force_and_deletes_it(self) -> None:
        b, stores_root, artifact_root = self.built_and_completed()
        build_record = self.publish_build_phase(b, stores_root, artifact_root)
        register_p = paths.record_path(b.store_id, "register", root=artifact_root)
        build_register = register_p.read_bytes()
        check_p = paths.record_path(b.store_id, OBSERVED_VIEW_CHECK_STEP, root=artifact_root)
        # A forced run's snapshot belongs to its build phase; completion takes none.
        snapshot = paths.force_snapshot_path(b.store_id, "20261021T110000Z", root=artifact_root)
        snapshot.mkdir()

        loaded = bundle.load(b.store_id, registry_root=stores_root)
        with patch.object(run, "utc_stamp", return_value=self.STAMP):
            written = register_release(loaded, registry_root=stores_root, artifact_root=artifact_root, phase="completion")

        archive = paths.replaced_dir(b.store_id, self.STAMP, root=artifact_root)
        store_p = paths.store_path(b.store_id, root=artifact_root)
        self.assertEqual((store_p / "version.txt").read_text(), "completed")
        # The Observed-Only Store's arrays are gone; its records and the check's verdict are kept.
        self.assertEqual(sorted(p.name for p in archive.iterdir()), ["records", "validation.yaml"])
        self.assertEqual(
            sorted(p.name for p in (archive / "records").iterdir()),
            [f"{OBSERVED_VIEW_CHECK_STEP}.json", "register.json"],
        )
        self.assertEqual((archive / "validation.yaml").read_bytes(), build_record)
        self.assertEqual((archive / "records" / "register.json").read_bytes(), build_register)
        self.assertEqual((archive / "records" / check_p.name).read_bytes(), check_p.read_bytes())
        self.assertEqual(register_p.read_bytes(), build_register, "the build phase's register record stays")
        self.assertEqual(
            sorted(p.name for p in paths.store_dir(b.store_id, root=artifact_root).iterdir()),
            sorted(["records", "replaced", "store.opengwasdb", snapshot.name]),
        )
        self.assertTrue(snapshot.is_dir(), "the completion phase never takes or consumes a snapshot")

        completion_register = json.loads(
            paths.record_path(b.store_id, "completion-register", root=artifact_root).read_text()
        )
        self.assertEqual(completion_register["step"], "completion-register")
        self.assertEqual(completion_register["replaced_archive"], str(archive))
        self.assertEqual(written["replaced"]["archive"], str(archive))
        self.assertEqual(yaml.safe_load((b.root / "validation.yaml").read_text())["replaced"]["archive"], str(archive))
        self.assertFalse(paths.publication_marker(b.store_id, root=artifact_root).exists())
        self.assertFalse(paths.partial_store_path(b.store_id, root=artifact_root).exists())

    def build_without_a_step_the_recipe_now_plans(self) -> tuple[Bundle, Path, Path]:
        """A build published before `post.overview` joined the recipe (#532, ADR 0044).

        The recipe plans a build-phase `overview`; the published build never ran it,
        and its register verified only the steps it ran. (Clumps, the original case,
        are planned in the completion phase only since #606.)
        """
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            self.STORE_ID,
            completion_state="reference_completed",
            command="complete-dense",
            options={"ld-panel": "/data/ld", "ancestry": "EUR"},
            post={
                "top_hits": False, "rho": False, "clumps": True,
                "ld_stores": {"EUR": "/ld/EUR"}, "overview": True, "validate": True,
            },
        )
        self.publish_build_phase(b, stores_root, artifact_root)
        register_p = paths.record_path(b.store_id, "register", root=artifact_root)
        late_p = paths.record_path(b.store_id, "overview", root=artifact_root)
        record = json.loads(register_p.read_text())
        record["inputs"] = [path for path in record["inputs"] if Path(path).stem != "overview"]
        register_p.write_text(json.dumps(record))
        late_p.unlink()
        return bundle.load(b.store_id, registry_root=stores_root), stores_root, artifact_root

    def test_a_post_step_added_after_the_build_published_is_not_required_of_it(self) -> None:
        b, stores_root, artifact_root = self.build_without_a_step_the_recipe_now_plans()
        planned = plan(b, artifact_root=artifact_root)
        self.assertIn("overview", [s.name for s in planned if s.phase == "build"], "the recipe plans it")

        written = register_release(b, registry_root=stores_root, artifact_root=artifact_root, phase="completion")

        # The elapsed total is the steps that ran: the build's and the completion's, not the missing one.
        ran = [s.name for s in planned if paths.record_path(b.store_id, s.name, root=artifact_root).is_file()]
        self.assertNotIn("overview", ran)
        self.assertEqual(written["observed"]["build_elapsed_s"], 5.0 * len(ran) - 5.0 * sum(
            1 for name in ran if name in ("register", "completion-register")))

    def test_an_earlier_register_that_cannot_say_what_it_verified_skips_nothing(self) -> None:
        """No register record, or one with no `inputs`: the missing `overview` record is required."""
        for name, damage in (
            ("missing", lambda record_p: record_p.unlink()),
            ("no inputs", lambda record_p: record_p.write_text(
                json.dumps({**json.loads(record_p.read_text()), "inputs": []}))),
        ):
            with self.subTest(name):
                with tempfile.TemporaryDirectory() as tmp:
                    self.td = Path(tmp)
                    b, stores_root, artifact_root = self.build_without_a_step_the_recipe_now_plans()
                    damage(paths.record_path(b.store_id, "register", root=artifact_root))
                    with self.assertRaises(MissingRecordError) as raised:
                        register_release(b, registry_root=stores_root, artifact_root=artifact_root, phase="completion")
                    self.assertIn("'overview'", str(raised.exception))

    def test_an_earlier_step_the_build_verified_is_still_required(self) -> None:
        b, stores_root, artifact_root = self.build_without_a_step_the_recipe_now_plans()
        paths.record_path(b.store_id, "build", root=artifact_root).unlink()

        with self.assertRaises(MissingRecordError) as raised:
            register_release(b, registry_root=stores_root, artifact_root=artifact_root, phase="completion")
        self.assertIn("'build'", str(raised.exception))

    def assert_completion_refused(self, check_stdout: str | None, reason: str) -> None:
        """With this check record stdout (None: no record), the completion phase changes nothing (#309)."""
        b, stores_root, artifact_root = self.built_and_completed(Path(tempfile.mkdtemp(dir=self.td)))
        self.publish_build_phase(b, stores_root, artifact_root)
        check_p = paths.record_path(b.store_id, OBSERVED_VIEW_CHECK_STEP, root=artifact_root)
        if check_stdout is None:
            check_p.unlink()
        else:
            check_record = json.loads(check_p.read_text())
            check_record["stdout"] = check_stdout
            check_p.write_text(json.dumps(check_record))

        def on_disk() -> dict[Path, tuple[int, bytes]]:
            trees = (paths.store_dir(b.store_id, root=artifact_root), b.root)
            return {
                p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b"")
                for tree in trees
                for p in tree.rglob("*")
            }

        before = on_disk()
        with self.assertRaises(RegisterError) as ctx:
            register_release(
                bundle.load(b.store_id, registry_root=stores_root),
                registry_root=stores_root,
                artifact_root=artifact_root,
                phase="completion",
            )
        self.assertIn(str(check_p), str(ctx.exception))
        self.assertIn(reason, str(ctx.exception))
        self.assertEqual(on_disk(), before)
        self.assertFalse(paths.publication_marker(b.store_id, root=artifact_root).exists())

    def test_a_failed_observed_view_check_is_refused_before_anything_changes(self) -> None:
        self.assert_completion_refused(observed_view_verdict(passed=False), "passed: false")

    def test_an_unreadable_observed_view_verdict_is_refused_before_anything_changes(self) -> None:
        for stdout, reason in (
            ("", "no verdict"),
            ("error: refused: not a Dense Store\n", "no verdict"),
            ('{"passed": true', "no verdict"),
            ('{"passed": "true", "failures": []}', 'passed: "true"'),
            ('{"passed": null, "failures": []}', "passed: null"),
            ('{"failures": []}', "no `passed`"),
            ('[{"passed": true}]', "no verdict"),
        ):
            with self.subTest(stdout=stdout):
                self.assert_completion_refused(stdout, reason)

    def test_a_missing_observed_view_check_record_is_refused_before_anything_changes(self) -> None:
        self.assert_completion_refused(None, "missing")

    def test_the_first_verdict_of_a_doubled_stdout_is_the_one_read(self) -> None:
        """`run.execute_step` can capture a step's output twice; the first object is the verdict."""
        self.assert_completion_refused(observed_view_verdict(passed=False) + observed_view_verdict(passed=True), "passed: false")

    def test_a_forced_runs_completion_phase_archives_the_store_it_replaces(self) -> None:
        """Forced, the completion phase archives as every forced replacement does, not deletes (#309)."""
        b, stores_root, artifact_root = self.built_and_completed()
        build_record = self.publish_build_phase(b, stores_root, artifact_root)
        build_register = paths.record_path(b.store_id, "register", root=artifact_root).read_bytes()

        with patch.object(run, "utc_stamp", return_value=self.STAMP):
            register_release(
                bundle.load(b.store_id, registry_root=stores_root),
                registry_root=stores_root,
                artifact_root=artifact_root,
                force=True,
                phase="completion",
            )

        archive = paths.replaced_dir(b.store_id, self.STAMP, root=artifact_root)
        self.assertEqual((paths.store_path(b.store_id, root=artifact_root) / "version.txt").read_text(), "completed")
        self.assertEqual(sorted(p.name for p in archive.iterdir()), ["records", "store.opengwasdb", "validation.yaml"])
        self.assertEqual((archive / "store.opengwasdb" / "version.txt").read_text(), "observed")
        self.assertEqual((archive / "store.opengwasdb" / "z" / "c" / "0.0").read_bytes(), b"observed chunk")
        self.assertEqual(sorted(p.name for p in (archive / "records").iterdir()), ["register.json"])
        self.assertEqual((archive / "records" / "register.json").read_bytes(), build_register)
        self.assertEqual((archive / "validation.yaml").read_bytes(), build_record)

    # A Hybrid release completing its own Store: OGS-00011's shape (#225).
    HYBRID_STORE_ID = "OGS-00072"

    def built_and_completed_hybrid(self) -> tuple[Bundle, Path, Path]:
        """A Hybrid release's two phases, its completed Store staged and nothing published (ADR 0037)."""
        return create_test_bundle_and_records(
            self.td,
            self.HYBRID_STORE_ID,
            layout="hybrid",
            completion_state="reference_completed",
            command="complete-hybrid",
            build_command="build-hybrid",
            options={"ld-panel": "/data/ld", "ancestry": "EUR"},
        )

    def register_completion(self, store_id: str, stores_root: Path, artifact_root: Path) -> dict[str, Any]:
        """Publish the build phase's Observed-Only Store, then register the completion over it."""
        partial = paths.partial_store_path(store_id, root=artifact_root)
        (partial / "version.txt").write_text("observed", encoding="utf-8")
        register_release(bundle.load(store_id, registry_root=stores_root), registry_root=stores_root, artifact_root=artifact_root)
        partial.mkdir()
        (partial / "version.txt").write_text("completed", encoding="utf-8")
        with patch.object(run, "utc_stamp", return_value=self.STAMP):
            return register_release(
                bundle.load(store_id, registry_root=stores_root),
                registry_root=stores_root,
                artifact_root=artifact_root,
                phase="completion",
            )

    def test_the_completion_record_carries_the_builds_rsid_conflict_counts(self) -> None:
        """The counts a Hybrid build reported survive the completion's own publication (#225).

        `complete-hybrid` reports no `rsid_conflicts`, so the completion carries
        the counts its build phase's record holds: the completed Store is the
        one those counts describe, and dropping them at the second publication
        would leave the shipped Validation Record without the evidence the
        owner's decision produced.
        """
        b, stores_root, artifact_root = self.built_and_completed_hybrid()
        set_build_stdout(
            self.HYBRID_STORE_ID,
            artifact_root,
            {
                "n_variants": 1000,
                "n_analyses": 2,
                "format_version": "0.2.0",
                "rsid_conflicts": {
                    "policy": "drop",
                    "n_keys": 7,
                    "n_variants": 9,
                    "sample": [{"key": "1:905:C:T", "names": ["rs199633771", "rs1"]}],
                },
            },
        )

        # A Hybrid completion publishes only on its sequence's recorded evidence,
        # which these records do not carry; `tests/release-identity` holds that check.
        with patch.object(release_identity, "require_sequence_evidence", return_value=None):
            written = self.register_completion(self.HYBRID_STORE_ID, stores_root, artifact_root)

        self.assertEqual(
            written["observed"]["rsid_conflicts"],
            {"policy": "drop", "n_keys": 7, "n_variants": 9},
            "the build's counts are the release's, not the phase's",
        )
        self.assertEqual(
            yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))["observed"]["rsid_conflicts"],
            {"policy": "drop", "n_keys": 7, "n_variants": 9},
        )

    def test_a_completion_whose_build_reported_no_counts_carries_none(self) -> None:
        """A build record with no `rsid_conflicts` block leaves the completion's record without it (#225)."""
        b, stores_root, artifact_root = self.built_and_completed_hybrid()
        set_build_stdout(
            self.HYBRID_STORE_ID,
            artifact_root,
            {"n_variants": 1000, "n_analyses": 2, "format_version": "0.2.0"},
        )

        # A Hybrid completion publishes only on its sequence's recorded evidence,
        # which these records do not carry; `tests/release-identity` holds that check.
        with patch.object(release_identity, "require_sequence_evidence", return_value=None):
            written = self.register_completion(self.HYBRID_STORE_ID, stores_root, artifact_root)

        self.assertNotIn("rsid_conflicts", written["observed"])
        self.assertNotIn(
            "rsid_conflicts",
            yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))["observed"],
        )

    def test_the_completion_phase_of_a_forced_entry_point_run_is_forced(self) -> None:
        """Forced is read from the build phase's register record: that phase used up the run's snapshot (#309).

        The entry point forces a release through its records snapshot, and the
        forced build phase's publication moves that snapshot into its archive,
        `replaced/<run stamp>/`. Its register record names that archive.
        """
        run_stamp, earlier_stamp = "20261021T130000Z", "20261021T100000Z"
        b, stores_root, artifact_root = self.built_and_completed()
        self.assertFalse(register.forced_completion(run_stamp, b.store_id, artifact_root), "nothing is published")
        self.publish_build_phase(b, stores_root, artifact_root)
        self.assertFalse(register.forced_completion(run_stamp, b.store_id, artifact_root), "an unforced build phase")
        built_as(paths.store_path(b.store_id, root=artifact_root), b.store_id)

        # A forced run of the published release: its build phase replaces the Store,
        # under a fresh release_id since its content changes (#627).
        create_test_bundle_and_records(
            self.td, b.store_id, completion_state="reference_completed", command="complete-dense",
            options={"ld-panel": "/data/ld", "ancestry": "EUR"}, release_revision=2,
        )
        partial = paths.partial_store_path(b.store_id, root=artifact_root)
        (partial / "version.txt").write_text("observed again", encoding="utf-8")
        paths.force_snapshot_path(b.store_id, run_stamp, root=artifact_root).mkdir()
        with patch.object(store_info_module, "_default_runner", reporting(f"{b.store_id}-r2")):
            register_release(
                bundle.load(b.store_id, registry_root=stores_root),
                registry_root=stores_root,
                artifact_root=artifact_root,
                force=True,
            )

        self.assertTrue(register.forced_completion(run_stamp, b.store_id, artifact_root))
        self.assertFalse(register.forced_completion(earlier_stamp, b.store_id, artifact_root), "another run")
        self.assertFalse(register.forced_completion(None, b.store_id, artifact_root), "outside the entry point")

    def test_unreadable_force_provenance_is_refused_and_nothing_is_deleted(self) -> None:
        """A build register record that cannot say whether the run forced is refused (#309).

        A `replaced_archive` that is neither text nor null, and a record that
        exists but is not a readable JSON object. Read as unforced, either
        would let a forced run's completion phase delete the Store it must
        archive. `force` is computed as the Snakefile's `completion_register`
        computes it.
        """
        def with_replaced_archive(value: Any) -> Callable[[dict[str, Any]], str]:
            return lambda record: json.dumps({**record, "replaced_archive": value})

        for case, rewrite in (
            ("a number", with_replaced_archive(42)),
            ("a list", with_replaced_archive(["replaced"])),
            ("malformed JSON", lambda record: json.dumps(record)[:-1]),
            ("not an object", lambda record: json.dumps([record])),
        ):
            with self.subTest(case=case):
                b, stores_root, artifact_root = self.built_and_completed(Path(tempfile.mkdtemp(dir=self.td)))
                self.publish_build_phase(b, stores_root, artifact_root)
                register_p = paths.record_path(b.store_id, "register", root=artifact_root)
                register_p.write_text(rewrite(json.loads(register_p.read_text())))

                with self.assertRaises(RegisterError) as ctx:
                    register_release(
                        bundle.load(b.store_id, registry_root=stores_root),
                        registry_root=stores_root,
                        artifact_root=artifact_root,
                        force=register.forced_completion("20261021T130000Z", b.store_id, artifact_root),
                        phase="completion",
                    )
                self.assertIn(str(register_p), str(ctx.exception))
                store_p = paths.store_path(b.store_id, root=artifact_root)
                self.assertEqual((store_p / "z" / "c" / "0.0").read_bytes(), b"observed chunk")
                self.assertTrue(paths.partial_store_path(b.store_id, root=artifact_root).is_dir())
                self.assertFalse((paths.store_dir(b.store_id, root=artifact_root) / "replaced").exists())
                self.assertFalse(paths.publication_marker(b.store_id, root=artifact_root).exists())

    # The key sets of the records Store Release Build wrote before #195, as
    # every published Store's records/ holds them (OGS-00001, 04, 09 and 11,
    # read on 21 Oct 2026). register.json has no `replaced_archive`, which
    # arrived with #195. OGS-00009's step records also carry `skipped` and
    # `skip_reason`.
    PRE_195_REGISTER_KEYS = frozenset({
        "argv", "elapsed_seconds", "end_time", "exit_code", "inputs", "opengwasdb_executable",
        "opengwasdb_rev", "opengwasdb_version", "outputs", "planned_argv", "published_store",
        "record_path", "start_time", "stderr", "stdout", "step", "store_id", "success",
    })
    PRE_195_STEP_KEYS = PRE_195_REGISTER_KEYS | {"skipped", "skip_reason"}

    def rewrite_record(self, record_p: Path, keys: frozenset[str], **values: Any) -> bytes:
        """`record_p` with exactly the key set `keys`: `values` set, every other key kept or dropped."""
        record = {**json.loads(record_p.read_text()), **values}
        record = {key: value for key, value in record.items() if key in keys}
        self.assertEqual(set(record), keys)
        record_p.write_text(json.dumps(record))
        return record_p.read_bytes()

    def assert_completed_and_deleted(self, b: Bundle, artifact_root: Path, build_register: bytes) -> None:
        """The completed Store is published; the replaced one is deleted, and its three records archived."""
        archive = paths.replaced_dir(b.store_id, self.STAMP, root=artifact_root)
        self.assertEqual((paths.store_path(b.store_id, root=artifact_root) / "version.txt").read_text(), "completed")
        self.assertEqual(sorted(p.name for p in archive.iterdir()), ["records", "validation.yaml"])
        self.assertEqual(
            sorted(p.name for p in (archive / "records").iterdir()),
            [f"{OBSERVED_VIEW_CHECK_STEP}.json", "register.json"],
        )
        self.assertEqual((archive / "records" / "register.json").read_bytes(), build_register)

    def test_a_build_register_record_from_before_195_completes_unforced(self) -> None:
        """No `replaced_archive`: written before #195, so no run of this release was forced since (#309).

        Every published Store's register record is like this, so completing
        a Store built before single-id completion (#305) meets it.
        """
        b, stores_root, artifact_root = self.built_and_completed()
        self.publish_build_phase(b, stores_root, artifact_root)
        register_p = paths.record_path(b.store_id, "register", root=artifact_root)
        build_register = self.rewrite_record(register_p, self.PRE_195_REGISTER_KEYS)

        force = register.forced_completion("20261021T130000Z", b.store_id, artifact_root)
        self.assertIs(force, False)
        with patch.object(run, "utc_stamp", return_value=self.STAMP):
            register_release(
                bundle.load(b.store_id, registry_root=stores_root),
                registry_root=stores_root,
                artifact_root=artifact_root,
                force=force,
                phase="completion",
            )

        self.assert_completed_and_deleted(b, artifact_root, build_register)

    def test_build_phase_records_from_before_195_hold_all_the_completion_phase_reads(self) -> None:
        """The completion phase registers over build-phase records shaped as published Stores' are (#309).

        `build`, `overview` and `validate` as OGS-00009's records/ holds them
        (it holds a `top-hits` record too, which a Dense build no longer plans, #357): their key set, a `validate` run without `--format json`
        that printed `valid`, and their elapsed seconds. The release's elapsed
        total counts them, and nothing else in the path reads them.
        """
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            self.STORE_ID,
            completion_state="reference_completed",
            command="complete-dense",
            options={"ld-panel": "/data/ld", "ancestry": "EUR"},
            post={"top_hits": True, "rho": False, "overview": True, "validate": True},
        )
        self.publish_build_phase(b, stores_root, artifact_root)
        partial = str(paths.partial_store_path(b.store_id, root=artifact_root))
        published = {
            "build": {"elapsed_seconds": 21298.442, "stdout": '{"n_analyses": 2, "n_variants": 1000}\n'},
            "overview": {"elapsed_seconds": 1.932, "stdout": f"wrote {partial}/overview.html\n"},
            "validate": {
                "elapsed_seconds": 4688.449, "stdout": "valid\n", "argv": ["opengwasdb", "validate", partial],
            },
        }
        for step, values in published.items():
            self.rewrite_record(
                paths.record_path(b.store_id, step, root=artifact_root),
                self.PRE_195_STEP_KEYS,
                published_store=None,
                skipped=False,
                skip_reason=None,
                **values,
            )
        build_register = self.rewrite_record(
            paths.record_path(b.store_id, "register", root=artifact_root), self.PRE_195_REGISTER_KEYS
        )

        with patch.object(run, "utc_stamp", return_value=self.STAMP):
            written = register_release(
                bundle.load(b.store_id, registry_root=stores_root),
                registry_root=stores_root,
                artifact_root=artifact_root,
                force=register.forced_completion("20261021T130000Z", b.store_id, artifact_root),
                phase="completion",
            )

        self.assert_completed_and_deleted(b, artifact_root, build_register)
        # The four build-phase steps above, then four completion steps of 5 s each.
        self.assertEqual(written["observed"]["build_elapsed_s"], 26008.823)
        self.assertEqual(written["status"], "passed")

    def test_a_marker_written_before_deletion_existed_still_archives(self) -> None:
        """A pending marker without `replaced_store`, as a crash before #309 left it, archives the Store."""
        b, stores_root, artifact_root = self.built_and_completed()
        build_record = self.publish_build_phase(b, stores_root, artifact_root)

        def crash_at(name: str) -> None:
            if name == "store-published":
                raise OSError("injected crash")

        with patch.object(run, "utc_stamp", return_value=self.STAMP), patch.object(run, "fault_boundary", side_effect=crash_at):
            with self.assertRaises(OSError):
                register_release(
                    bundle.load(b.store_id, registry_root=stores_root),
                    registry_root=stores_root,
                    artifact_root=artifact_root,
                    phase="completion",
                )
        marker_p = paths.publication_marker(b.store_id, root=artifact_root)
        marker = json.loads(marker_p.read_text())
        self.assertEqual(marker.pop("replaced_store"), "delete")
        marker_p.write_text(json.dumps(marker))

        register.complete_publication(b.store_id, artifact_root)

        archive = paths.replaced_dir(b.store_id, self.STAMP, root=artifact_root)
        self.assertEqual((archive / "store.opengwasdb" / "version.txt").read_text(), "observed")
        self.assertEqual(sorted(p.name for p in (archive / "records").iterdir()), ["register.json"])
        self.assertEqual((archive / "validation.yaml").read_bytes(), build_record)
        self.assertEqual((paths.store_path(b.store_id, root=artifact_root) / "version.txt").read_text(), "completed")
        self.assertFalse(marker_p.exists())

    def test_a_completion_that_read_its_staged_store_is_drift(self) -> None:
        """The published Store `complete` reads must be in its record as planned, never staged.

        Normalising every `.partial` token back would turn a completion that
        read its own staged Store into its plan's argv, a wrong answer that
        looks right. Only the destination is staged (ADR 0037).
        """
        b, stores_root, artifact_root = self.built_and_completed()
        complete = next(s for s in plan(b, artifact_root=artifact_root) if s.name == "complete")
        record = json.loads(paths.record_path(b.store_id, "complete", root=artifact_root).read_text())
        partial = str(paths.partial_store_path(b.store_id, root=artifact_root))
        self.assertEqual(check_argv_drift(complete, record, b.store_id, artifact_root=artifact_root), (True, False))

        record["argv"][complete.published_store_arg] = partial
        with self.assertRaises(ArgvDriftError) as ctx:
            check_argv_drift(complete, record, b.store_id, artifact_root=artifact_root)
        self.assertIn("published Store", str(ctx.exception))

    def test_the_completed_record_times_every_step_of_the_release(self) -> None:
        """`build_elapsed_s` sums every step's elapsed seconds, the build phase's too.

        Each fixture record took 5 s: `build`, `overview` and `validate`, then
        `complete`, `completion-overview`, `completion-validate` and
        `completion-observed-view-check`.
        """
        b, stores_root, artifact_root = self.built_and_completed()
        self.publish_build_phase(b, stores_root, artifact_root)
        built = yaml.safe_load((b.root / "validation.yaml").read_text())
        self.assertEqual(built["observed"]["build_elapsed_s"], 15.0)

        written = register_release(
            bundle.load(b.store_id, registry_root=stores_root),
            registry_root=stores_root,
            artifact_root=artifact_root,
            phase="completion",
        )
        self.assertEqual(written["observed"]["build_elapsed_s"], 35.0)

    def test_a_replacement_in_the_same_second_takes_its_own_stamp(self) -> None:
        """A forced run's build phase may archive at the same second; completion's stamp is still new."""
        b, stores_root, artifact_root = self.built_and_completed()
        self.publish_build_phase(b, stores_root, artifact_root)
        taken = paths.replaced_dir(b.store_id, self.STAMP, root=artifact_root)
        taken.mkdir(parents=True)
        # An archive names what it served, or no publication proceeds (#627).
        (taken / "validation.yaml").write_text(yaml.safe_dump({"status": "passed", "observed": {"release_id": "earlier"}}))

        with patch.object(run, "utc_stamp", return_value=self.STAMP):
            register_release(
                bundle.load(b.store_id, registry_root=stores_root),
                registry_root=stores_root,
                artifact_root=artifact_root,
                phase="completion",
            )

        self.assertEqual(sorted(p.name for p in taken.iterdir()), ["validation.yaml"])
        archive = paths.replaced_dir(b.store_id, f"{self.STAMP}-2", root=artifact_root)
        self.assertEqual(sorted(p.name for p in archive.iterdir()), ["records", "validation.yaml"])


class TestCommittedRevision(unittest.TestCase):
    """`committed_revision` names the commit a file came from, or None when it is not that commit."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def test_revision_of_committed_modified_and_untracked_files(self) -> None:
        record = self.repo / "validation.yaml"
        self.assertIsNone(register.committed_revision(record), "not a git repository")

        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "test")
        record.write_text("status: passed\n", encoding="utf-8")
        self.assertIsNone(register.committed_revision(record), "untracked")

        self.git("add", "validation.yaml")
        self.git("commit", "-q", "-m", "candidate")
        self.assertEqual(register.committed_revision(record), self.git("rev-parse", "HEAD"))

        record.write_text("status: failed\n", encoding="utf-8")
        self.assertIsNone(register.committed_revision(record), "modified since its commit")


class TestArgvDriftAndResumptionDivergence(unittest.TestCase):
    """Argv drift detection, staging normalization, and complete-dense-resume divergence."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_argv_drift_check_fails_and_names_difference(self) -> None:
        """Executed argv differing from planned argv raises ArgvDriftError and names difference."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00044")

        # Mutate build record's executed argv to introduce drift (e.g. changed worker count)
        build_rec_p = paths.record_path("OGS-00044", "build", root=artifact_root)
        rec = json.loads(build_rec_p.read_text(encoding="utf-8"))
        rec["argv"].append("--unexpected-flag")
        run.write_record_atomically(rec, build_rec_p)

        with self.assertRaises(ArgvDriftError) as ctx:
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        err_msg = str(ctx.exception)
        self.assertIn("build", err_msg)
        self.assertIn("OGS-00044", err_msg)
        self.assertIn("--unexpected-flag", err_msg)
        self.assertIn("Planned:", err_msg)
        self.assertIn("Executed:", err_msg)

    def _build_record_from_before_428(self, store_id: str) -> tuple[Bundle, Path, Path, Step, dict[str, Any], Path]:
        """A release whose `build` record was written before #428: it names no Admission record."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, store_id)
        planned = next(s for s in plan(b, artifact_root=artifact_root) if s.name == "build")
        record_p = paths.record_path(store_id, "build", root=artifact_root)
        record = json.loads(record_p.read_text(encoding="utf-8"))
        expected = str(paths.admission_record_path(store_id, root=artifact_root))
        for key in ("argv", "planned_argv"):
            index = record[key].index("--admission-record")
            self.assertEqual(record[key][index + 1], expected)
            record[key] = [*record[key][:index], *record[key][index + 2:]]
        run.write_record_atomically(record, record_p)
        # The fixture is the case under test: the plan composes the pair, the record names none.
        self.assertIn("--admission-record", planned.argv)
        self.assertNotIn("--admission-record", " ".join(record["argv"]))
        return b, stores_root, artifact_root, planned, record, record_p

    def test_a_build_record_from_before_428_registers_without_drift(self) -> None:
        """A record naming no Admission record matches a plan that differs by the composed pair alone (#428).

        Every Store published before #428 has such a `build` record, and its
        build-phase `register` reruns whenever a post step does, a new Indexed
        Variant Subset for one. The flag writes a side record beside the Store
        and changes no Store data (ADR 0037, amended).
        """
        b, stores_root, artifact_root, planned, record, _ = self._build_record_from_before_428("OGS-00047")
        self.assertEqual(check_argv_drift(planned, record, b.store_id, artifact_root=artifact_root), (True, False))
        validation = register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        self.assertEqual(validation["observed"]["n_variants"], 1000)
        self.assertTrue(paths.store_path(b.store_id, root=artifact_root).is_dir(), "the staged Store was not published")

    def test_a_build_record_naming_another_admission_record_is_drift(self) -> None:
        """Only a record that names *no* Admission record is tolerated, never one put elsewhere."""
        b, stores_root, artifact_root, planned, record, record_p = self._build_record_from_before_428("OGS-00048")
        record["argv"] = [*record["argv"], "--admission-record", "/elsewhere.admission"]
        run.write_record_atomically(record, record_p)
        with self.assertRaises(ArgvDriftError) as ctx:
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        self.assertIn("/elsewhere.admission", str(ctx.exception))

    def test_a_build_record_from_before_428_that_differs_otherwise_is_drift(self) -> None:
        """The pair is the one difference tolerated; any other token is still drift."""
        b, stores_root, artifact_root, planned, record, record_p = self._build_record_from_before_428("OGS-00049")
        record["argv"] = [*record["argv"], "--unexpected-flag"]
        run.write_record_atomically(record, record_p)
        with self.assertRaises(ArgvDriftError) as ctx:
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        self.assertIn("--unexpected-flag", str(ctx.exception))

    def test_complete_dense_resume_accepted_and_recorded_as_resumed_true(self) -> None:
        """complete-dense-resume is accepted as legitimate divergence for complete-dense and marked resumed: true."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00045",
            completion_state="reference_completed",
            command="complete-dense",
            derived_from="OGS-00042",
        )

        # Update complete record's argv to complete-dense-resume with checkpoint path
        comp_rec_p = paths.record_path("OGS-00045", "complete", root=artifact_root)
        rec = json.loads(comp_rec_p.read_text(encoding="utf-8"))
        ckpt_path = str(paths.partial_store_path("OGS-00045", root=artifact_root).parent / ".store.opengwasdb.partial.checkpoint")
        rec["argv"] = ["opengwasdb", "complete-dense-resume", ckpt_path]
        run.write_record_atomically(rec, comp_rec_p)

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        self.assertTrue(val_data["observed"].get("resumed"), "Expected observed.resumed to be True")

    def test_complete_dense_without_resume_has_no_resumed_flag(self) -> None:
        """complete-dense run without resume registers normally without resumed: true."""
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00046",
            completion_state="reference_completed",
            command="complete-dense",
            derived_from="OGS-00042",
        )

        val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root)
        self.assertNotIn("resumed", val_data["observed"])

    def test_missing_step_record_raises_missing_record_error(self) -> None:
        """Missing required step record raises MissingRecordError naming the step."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00047")

        # Delete overview.json record
        overview_rec_p = paths.record_path("OGS-00047", "overview", root=artifact_root)
        overview_rec_p.unlink()

        with self.assertRaises(MissingRecordError) as ctx:
            register_release(b, registry_root=stores_root, artifact_root=artifact_root)

        self.assertIn("overview", str(ctx.exception))
        self.assertIn("OGS-00047", str(ctx.exception))


class TestRegisterStrictSeamAndTripwires(unittest.TestCase):
    """Assert register opens NO Store files, runs NO subprocesses, and re-runs NO validation."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_tripwires_register_opens_no_store_and_reruns_no_validation(self) -> None:
        """Strict seam proof (ADR 0023): register opens no Store internals and spawns no subprocesses."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00048")
        target_store_dir = paths.store_path("OGS-00048", root=artifact_root)
        partial_store_dir = paths.partial_store_path("OGS-00048", root=artifact_root)

        # Place fake files inside partial store directory
        (partial_store_dir / "manifest.json").write_text('{"store_id": "test"}')
        (partial_store_dir / "analyses.tsv").write_text("analysis_id\n")

        real_open = builtins.open
        store_read_attempts: list[str] = []

        def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            path_str = str(file)
            # Tripwire: flag any attempt to read inside store.opengwasdb or store.opengwasdb.partial
            if (
                (str(partial_store_dir) in path_str and not path_str.endswith(".checkpoint"))
                or (str(target_store_dir) in path_str and not path_str.endswith(".checkpoint"))
            ):
                mode = args[0] if args else kwargs.get("mode", "r")
                if "r" in mode:
                    store_read_attempts.append(path_str)
                    raise AssertionError(f"Tripwire: register illegally opened Store file {path_str} in mode {mode!r}")
            return real_open(file, *args, **kwargs)

        subprocess_attempts: list[list[str]] = []

        def guarded_popen(*args: Any, **kwargs: Any) -> Any:
            cmd = args[0] if args else kwargs.get("args")
            subprocess_attempts.append(list(cmd))
            raise AssertionError(f"Tripwire: register illegally invoked subprocess: {cmd}")

        original_popen = subprocess.Popen
        try:
            builtins.open = guarded_open  # type: ignore[assignment]
            subprocess.Popen = guarded_popen  # type: ignore[assignment]

            # Execute registration
            val_data = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=True)
            self.assertEqual(val_data["status"], "passed")
        finally:
            builtins.open = real_open  # type: ignore[assignment]
            subprocess.Popen = original_popen  # type: ignore[assignment]

        self.assertEqual(store_read_attempts, [], "Register attempted to read Store internal files")
        self.assertEqual(subprocess_attempts, [], "Register attempted to spawn subprocesses")


class TestVariantReferenceRegistration(unittest.TestCase):
    """Register validates the variant-reference step argv with staged-path normalization (#145/#147)."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.td = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _declaring_bundle(self) -> tuple[Bundle, Path, Path, str]:
        ref = str(self.td / "refs" / "panel.tsv.gz")
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00042",
            options={"variant-reference": ref, "source-assembly": "hg38"},
            variant_reference={"output": ref, "options": {"n-workers": 4}},
        )
        return b, stores_root, artifact_root, ref

    def test_normalization_maps_staged_output_path_back(self) -> None:
        """The staged `--output-path` normalizes to the declared destination."""
        target = Path("/refs/panel.tsv.gz")
        planned = Step(
            name="variant-reference",
            argv=["opengwasdb", "extract-variant-reference", "/m.tsv", "--output-path", str(target)],
            inputs=[],
            outputs=[target],
        )
        staged = str(run.variant_reference_partial_path(target))
        executed = ["opengwasdb", "extract-variant-reference", "/m.tsv", "--output-path", staged]
        self.assertEqual(
            register.normalize_executed_argv_for_variant_reference(executed, planned),
            planned.argv,
        )

    def test_planned_extraction_record_registers_without_drift(self) -> None:
        """A staged extraction record registers cleanly against the planned argv."""
        b, stores_root, artifact_root, ref = self._declaring_bundle()
        rec = run.load_record(b.store_id, "variant-reference", root=artifact_root)
        self.assertIsNotNone(rec)
        self.assertIn(str(run.variant_reference_partial_path(Path(ref))), rec["argv"])

        val = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)
        self.assertEqual(val["status"], "passed")

    def test_skipped_extraction_record_registers_without_drift(self) -> None:
        """A skipped record carries the planned argv and registers cleanly."""
        b, stores_root, artifact_root, _ref = self._declaring_bundle()
        rec_p = paths.record_path(b.store_id, "variant-reference", root=artifact_root)
        rec = json.loads(rec_p.read_text(encoding="utf-8"))
        rec["argv"] = list(rec["planned_argv"])
        rec["skipped"] = True
        rec["skip_reason"] = "provided"
        rec["elapsed_seconds"] = 0.0
        run.write_record_atomically(rec, rec_p)

        val = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)
        self.assertEqual(val["status"], "passed")

    def test_drifted_extraction_record_raises(self) -> None:
        """A changed extract flag is caught as argv drift."""
        b, stores_root, artifact_root, _ref = self._declaring_bundle()
        rec_p = paths.record_path(b.store_id, "variant-reference", root=artifact_root)
        rec = json.loads(rec_p.read_text(encoding="utf-8"))
        idx = rec["argv"].index("--n-workers")
        rec["argv"][idx + 1] = "8"
        run.write_record_atomically(rec, rec_p)

        with self.assertRaises(ArgvDriftError):
            register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)

    def test_observed_records_extracted_when_the_pre_stage_ran(self) -> None:
        """A declared pre-stage that executed records variant_reference=extracted."""
        b, stores_root, artifact_root, _ref = self._declaring_bundle()
        val = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)
        self.assertEqual(val["observed"]["variant_reference"], "extracted")

        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(written["observed"]["variant_reference"], "extracted")

    def test_observed_records_provided_when_the_pre_stage_was_skipped(self) -> None:
        """A skipped pre-stage records variant_reference=provided."""
        b, stores_root, artifact_root, _ref = self._declaring_bundle()
        rec_p = paths.record_path(b.store_id, "variant-reference", root=artifact_root)
        rec = json.loads(rec_p.read_text(encoding="utf-8"))
        rec["argv"] = list(rec["planned_argv"])
        rec["skipped"] = True
        rec["skip_reason"] = "provided"
        run.write_record_atomically(rec, rec_p)

        val = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)
        self.assertEqual(val["observed"]["variant_reference"], "provided")

        written = yaml.safe_load((b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(written["observed"]["variant_reference"], "provided")

    def test_observed_records_provided_when_only_the_build_option_names_a_panel(self) -> None:
        """A build option naming a panel with no declared pre-stage (OGS-00004/5) is provided."""
        ref = str(self.td / "refs" / "shared-panel.txt")
        b, stores_root, artifact_root = create_test_bundle_and_records(
            self.td,
            "OGS-00043",
            options={"variant-reference": ref, "source-assembly": "hg38"},
        )
        self.assertNotIn("variant-reference", [s.name for s in plan(b, artifact_root=artifact_root)])

        val = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)
        self.assertEqual(val["observed"]["variant_reference"], "provided")

    def test_observed_records_no_variant_reference_key_when_unused(self) -> None:
        """A release that uses no variant reference carries no provenance key."""
        b, stores_root, artifact_root = create_test_bundle_and_records(self.td, "OGS-00044")
        val = register_release(b, registry_root=stores_root, artifact_root=artifact_root, publish=False)
        self.assertNotIn("variant_reference", val["observed"])


class TestStoreSizeOnDisk(unittest.TestCase):
    """`ogstores.store_size.store_size_on_disk`, the one byte counter (#502; #538's ruling 1):
    regular files only, and no symbolic link followed, to a file or to a directory."""

    def test_it_counts_regular_files_and_follows_no_link(self) -> None:
        from ogstores.store_size import store_size_on_disk

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            elsewhere = root / "elsewhere"
            (elsewhere / "dir").mkdir(parents=True)
            (elsewhere / "file").write_bytes(b"x" * 1000)
            (elsewhere / "dir" / "inner").write_bytes(b"x" * 500)
            store = root / "store"
            (store / "sub").mkdir(parents=True)
            (store / "zarr.json").write_bytes(b"x" * 7)
            (store / "sub" / "chunk").write_bytes(b"x" * 5)
            self.assertEqual(store_size_on_disk(store), 12, "a symlink-free tree: every regular file")
            (store / "file-link").symlink_to(elsewhere / "file")
            (store / "sub" / "nested-link").symlink_to(elsewhere / "file")
            (store / "dir-link").symlink_to(elsewhere / "dir")
            self.assertEqual(store_size_on_disk(store), 12, "no link is followed")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads a chmod 000 directory")
    def test_an_unreadable_directory_raises_rather_than_being_skipped(self) -> None:
        from ogstores.store_size import store_size_on_disk

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store"
            (store / "locked").mkdir(parents=True)
            (store / "locked" / "chunk").write_bytes(b"x" * 5)
            (store / "locked").chmod(0)
            try:
                with self.assertRaises(PermissionError):
                    store_size_on_disk(store)
            finally:
                (store / "locked").chmod(0o755)


if __name__ == "__main__":
    unittest.main()
