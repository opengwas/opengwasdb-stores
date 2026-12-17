#!/usr/bin/env python3
"""Release identity: a changed build never claims a served `release_id` (#627).

Every fixture is synthetic and lives in its own temporary directory: a
registry, an artifact root and fake Store directories. No engine runs; where
the engine's `info` is the evidence, a stub answers from a JSON file inside
the fake Store, as the engine would from its manifest.

Seams: `plan` (the identities passed to the engine), `register_release`
(publication, before anything is replaced), `run.prepare_release_run` and
`run.resume_argv_for_completion` (retry), and `release_identity.resolve`
(a pinned lookup).
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from ogstores import bundle, engine, paths, register, release_identity, run
from ogstores import store_info as store_info_module
from ogstores.plan import OBSERVED_VIEW_CHECK_STEP, plan
from ogstores.release_identity import ReleaseIdentityError

STORE_ID = "OGS-00042"
CURRENT = "a9e8bc825af692cdb5bb7cba39d56d11654fcebe"
NEWER = "b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0"
SUPERSEDED = "45ea0397bbd368a30028227814b4e93f19693c8b"


def write_bundle(root: Path, *, completes: bool, revision: Any = None, store_id: str = STORE_ID) -> bundle.Bundle:
    """A registry bundle: Dense Observed-Only, or Dense completing its own Store."""
    stores, artifacts = root / "stores", root / "artifacts"
    (stores / store_id).mkdir(parents=True, exist_ok=True)
    (artifacts / store_id / "records").mkdir(parents=True, exist_ok=True)
    release = {
        "store_id": store_id, "label": "identity", "status": "candidate", "source_collection_id": "c",
        "association_coverage": "gwas", "derived_from": None, "created_at": "2026-12-17T00:00:00Z",
        "description": "fixture", "source_snapshot_id": "s", "release_kind": "pilot", "generator": {"command": "g"},
    }
    build: dict[str, Any] = {
        "store_id": store_id, "layout": "dense",
        "completion_state": "reference_completed" if completes else "observed_only",
        "post": {"top_hits": False, "rho": False, "overview": True, "validate": True},
        "artifacts": {"root": str(artifacts)},
        "build": {"command": "build-dense-vcf", "options": {"source-assembly": "hg38"}},
    }
    if completes:
        build["complete"] = {"command": "complete-dense", "options": {"ld-panel": "/data/ld", "ancestry": "EUR"}}
    if revision is not None:
        build[release_identity.REVISION_KEY] = revision
    (stores / store_id / "release.yaml").write_text(yaml.safe_dump(release), encoding="utf-8")
    (stores / store_id / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
    (stores / store_id / "analyses.tsv").write_text("analysis_id\tsource_file\na1\t/x/a1.vcf.gz\n", encoding="utf-8")
    return bundle.load(store_id, registry_root=stores)


def write_records(b: bundle.Bundle, artifacts: Path, phase: str, *, producer: str | None = CURRENT,
                  validator: str | None = None) -> None:
    """A successful record for each of `phase`'s planned steps, as staging ran them."""
    partial = paths.partial_store_path(b.store_id, root=artifacts)
    store_token = str(paths.store_path(b.store_id, root=artifacts))
    for step in plan(b, artifact_root=artifacts):
        if step.phase != phase:
            continue
        argv = [
            token if index == step.published_store_arg or token != store_token else str(partial)
            for index, token in enumerate(step.argv)
        ]
        stdout = ""
        if step.name in ("build", "complete"):
            stdout = json.dumps({"n_variants": 10, "n_analyses": 1, "format_version": "0.3.0"}) + "\n"
        elif step.name in ("validate", "completion-validate"):
            stdout = json.dumps({"errors": [], "ok": True, "warnings": []}) + "\n"
        elif step.name == OBSERVED_VIEW_CHECK_STEP:
            stdout = json.dumps({"seed": 20261021, "totals": {}, "failures": [], "passed": True}) + "\n"
        commit = producer if step.name in ("build", "complete") else (validator or producer or CURRENT)
        record: dict[str, Any] = {
            "step": step.name, "store_id": b.store_id, "exit_code": 0, "success": True,
            "start_time": "2026-12-17T00:00:00Z", "end_time": "2026-12-17T00:00:05Z", "elapsed_seconds": 5.0,
            "argv": argv, "planned_argv": list(step.argv),
            "inputs": [str(p) for p in step.inputs], "outputs": [str(p) for p in step.outputs],
            "opengwasdb_version": "0.35.0", "opengwasdb_executable": "/fake/bin/opengwasdb",
            "stdout": stdout, "stderr": "",
            "record_path": str(paths.record_path(b.store_id, step.name, root=artifacts)),
        }
        if commit is not None:
            record["opengwasdb_rev"] = commit
        run.write_record_atomically(record, paths.record_path(b.store_id, step.name, root=artifacts))


def fake_store(path: Path, release_id: str, content: str, store_id: str = STORE_ID) -> Path:
    """A fake Store whose `info` (the stub below) reports `release_id`, fingerprinted by `content`."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "info.json").write_text(json.dumps({"store_id": store_id, "release_id": release_id}), encoding="utf-8")
    (path / "data.bin").write_text(content, encoding="utf-8")
    return path


def info_stub(argv: Any) -> subprocess.CompletedProcess[str]:
    """`opengwasdb info --format json [--fingerprint]` as the engine answers it for a fake Store."""
    store = Path(argv[2])
    try:
        payload = json.loads((store / "info.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 2, "", f"{store}: not a Store")
    if "--fingerprint" in argv:
        payload["fingerprint"] = {"algorithm": "fixture", "sha256": (store / "data.bin").read_text(encoding="utf-8")}
    return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")


def registered(b: bundle.Bundle, **observed: Any) -> bytes:
    """Write a validated record for `b` as registry history, and return its bytes."""
    text = yaml.safe_dump({"status": "passed", "observed": observed})
    (b.root / "validation.yaml").write_text(text, encoding="utf-8")
    return text.encode()


def release_ids(steps: list[Any]) -> dict[str, str]:
    return {step.name: step.argv[step.argv.index("--release-id") + 1] for step in steps if "--release-id" in step.argv}


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.artifacts = self.td / "artifacts"
        info = patch.object(store_info_module, "_default_runner", info_stub)
        info.start()
        self.addCleanup(info.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def reload(self, b: bundle.Bundle) -> bundle.Bundle:
        return bundle.load(b.store_id, registry_root=self.td / "stores")

    def register(self, b: bundle.Bundle, **kwargs: Any) -> dict[str, Any]:
        return register.register_release(
            self.reload(b), registry_root=self.td / "stores", artifact_root=self.artifacts, **kwargs
        )


class TestPlanAllocatesIdentities(Fixture):
    """`plan` is the one place a release's `--release-id` comes from."""

    def test_a_first_release_keeps_the_identities_it_always_had(self) -> None:
        b = write_bundle(self.td, completes=True)
        self.assertEqual(
            release_ids(plan(b, artifact_root=self.artifacts)),
            {"build": "OGS-00042", "complete": "OGS-00042-completed"},
        )

    def test_a_declared_revision_gives_both_phases_fresh_identities(self) -> None:
        b = write_bundle(self.td, completes=True, revision=2)
        self.assertEqual(
            release_ids(plan(b, artifact_root=self.artifacts)),
            {"build": "OGS-00042-r2", "complete": "OGS-00042-r2-completed"},
        )

    def test_an_observed_only_rebuild_takes_its_revision(self) -> None:
        b = write_bundle(self.td, completes=False, revision=7)
        self.assertEqual(release_ids(plan(b, artifact_root=self.artifacts)), {"build": "OGS-00042-r7"})

    def test_a_revision_that_is_not_a_whole_number_above_one_is_refused(self) -> None:
        for bad in (1, 0, True, "2", 2.0):
            with self.subTest(bad=bad):
                b = write_bundle(self.td, completes=True, revision=bad)
                with self.assertRaisesRegex(ValueError, "release_revision"):
                    plan(b, artifact_root=self.artifacts)


class TestRegisterRefusesAServedIdentity(Fixture):
    """Different content never claims a served `release_id`; it is refused before anything is replaced."""

    def staged(self, *, completes: bool = False, revision: Any = None, content: str = "new") -> bundle.Bundle:
        b = write_bundle(self.td, completes=completes, revision=revision)
        write_records(b, self.artifacts, "build")
        rid = release_identity.release_id(b, completed=False)
        fake_store(paths.partial_store_path(b.store_id, root=self.artifacts), rid, content)
        return b

    def test_a_staging_root_cannot_publish_a_registered_release_id_again(self) -> None:
        # The registry says OGS-00042 served its completed release; this root has never seen it.
        b = self.staged(completes=True)
        before = registered(b, completion_state="reference_completed")

        with self.assertRaisesRegex(ReleaseIdentityError, "release OGS-00042,.*already served.*release_revision: 2"):
            self.register(b)

        self.assertEqual((b.root / "validation.yaml").read_bytes(), before)
        self.assertFalse(paths.store_path(b.store_id, root=self.artifacts).exists())
        self.assertTrue(paths.partial_store_path(b.store_id, root=self.artifacts).is_dir())
        self.assertFalse(paths.publication_marker(b.store_id, root=self.artifacts).exists())

    def test_the_completed_identity_of_a_registered_release_is_refused_to_a_new_completion(self) -> None:
        b = write_bundle(self.td, completes=True)
        registered(b, completion_state="reference_completed", release_id="OGS-00042-completed")
        write_records(b, self.artifacts, "build")
        write_records(b, self.artifacts, "completion")
        run.write_record_atomically(
            {"step": "register", "inputs": []}, paths.record_path(b.store_id, "register", root=self.artifacts)
        )
        fake_store(paths.store_path(b.store_id, root=self.artifacts), "OGS-00042", "observed")
        fake_store(paths.partial_store_path(b.store_id, root=self.artifacts), "OGS-00042-completed", "per-variant N")

        with self.assertRaisesRegex(ReleaseIdentityError, "OGS-00042-completed"):
            self.register(b, phase="completion")
        self.assertEqual(
            json.loads((paths.store_path(b.store_id, root=self.artifacts) / "info.json").read_text())["release_id"],
            "OGS-00042",
        )

    def test_an_observed_only_record_from_before_627_claims_the_store_id(self) -> None:
        b = self.staged()
        registered(b, completion_state="observed_only")
        with self.assertRaisesRegex(ReleaseIdentityError, "release OGS-00042,"):
            self.register(b)

    def test_a_declared_revision_publishes_and_records_its_identity(self) -> None:
        b = self.staged(completes=True, revision=2)
        registered(b, completion_state="reference_completed")

        written = self.register(b)

        self.assertEqual(written["observed"]["release_id"], "OGS-00042-r2")
        recorded = yaml.safe_load((b.root / "validation.yaml").read_text())
        self.assertEqual(recorded["observed"]["release_id"], "OGS-00042-r2")

    def test_a_first_release_records_its_first_identity(self) -> None:
        b = self.staged()
        self.assertEqual(self.register(b)["observed"]["release_id"], "OGS-00042")

    def test_an_archived_predecessor_still_claims_its_identity(self) -> None:
        b = self.staged(revision=2)
        archive = paths.replaced_dir(b.store_id, "20261201T000000Z", root=self.artifacts)
        archive.mkdir(parents=True)
        (archive / "validation.yaml").write_text(
            yaml.safe_dump({"status": "passed_with_warnings", "observed": {"release_id": "OGS-00042-r2"}}),
            encoding="utf-8",
        )
        registered(b, release_id="OGS-00042-r3")

        with self.assertRaisesRegex(ReleaseIdentityError, r"archived in .*20261201T000000Z.*release_revision: 4"):
            self.register(b)

    def test_a_forced_rebuild_with_changed_content_keeps_the_live_release(self) -> None:
        b = self.staged(content="rebuilt")
        before = registered(b, release_id="OGS-00042")
        live = fake_store(paths.store_path(b.store_id, root=self.artifacts), "OGS-00042", "served")

        with self.assertRaisesRegex(ReleaseIdentityError, "already served"):
            self.register(b, force=True)

        self.assertEqual((live / "data.bin").read_text(), "served")
        self.assertEqual((b.root / "validation.yaml").read_bytes(), before)
        self.assertFalse((paths.store_dir(b.store_id, root=self.artifacts) / "replaced").exists())

    def test_a_forced_rebuild_whose_content_is_unchanged_may_keep_its_identity(self) -> None:
        b = self.staged(content="same")
        registered(b, release_id="OGS-00042")
        fake_store(paths.store_path(b.store_id, root=self.artifacts), "OGS-00042", "same")

        written = self.register(b, force=True)

        self.assertEqual(written["observed"]["release_id"], "OGS-00042")
        self.assertIsNotNone(written["replaced"])

    def test_a_candidate_record_served_nothing(self) -> None:
        b = self.staged()
        (b.root / "validation.yaml").write_text(yaml.safe_dump({"status": "candidate"}), encoding="utf-8")
        self.assertEqual(self.register(b)["observed"]["release_id"], "OGS-00042")

    def test_the_completion_phase_follows_its_own_build_phase(self) -> None:
        b = self.staged(completes=True, revision=3)
        self.register(b)
        write_records(b, self.artifacts, "completion")
        fake_store(paths.partial_store_path(b.store_id, root=self.artifacts), "OGS-00042-r3-completed", "done")

        written = self.register(b, phase="completion")

        self.assertEqual(written["observed"]["release_id"], "OGS-00042-r3-completed")
        served = [entry.release_id for entry in release_identity.served(self.reload(b), self.artifacts)]
        self.assertEqual(served, ["OGS-00042-r3-completed", "OGS-00042-r3", "OGS-00042-r3"])


class TestSupersededCompletionIsNeverReused(Fixture):
    """OGS-00011's case: a successful completion under a superseded rule, its output staged, never published."""

    def completed(self, *, producer: str | None, validator: str | None = None) -> bundle.Bundle:
        b = write_bundle(self.td, completes=True)
        write_records(b, self.artifacts, "build")
        self.register_build_phase(b)
        write_records(b, self.artifacts, "completion", producer=producer, validator=validator)
        fake_store(paths.partial_store_path(b.store_id, root=self.artifacts), "OGS-00042-completed", "completed")
        return b

    def register_build_phase(self, b: bundle.Bundle) -> None:
        fake_store(paths.partial_store_path(b.store_id, root=self.artifacts), "OGS-00042", "observed")
        self.register(b)

    def test_registration_refuses_a_completion_the_superseded_engine_wrote(self) -> None:
        b = self.completed(producer=SUPERSEDED)
        before = (b.root / "validation.yaml").read_bytes()

        with self.assertRaisesRegex(ReleaseIdentityError, f"complete.json was written by opengwasdb {SUPERSEDED}"):
            self.register(b, phase="completion")

        self.assertEqual((b.root / "validation.yaml").read_bytes(), before)
        live = paths.store_path(b.store_id, root=self.artifacts)
        self.assertEqual(json.loads((live / "info.json").read_text())["release_id"], "OGS-00042")
        self.assertTrue(paths.partial_store_path(b.store_id, root=self.artifacts).is_dir(), "the output is kept")

    def test_registration_refuses_a_completion_whose_producer_is_unrecorded(self) -> None:
        b = self.completed(producer=None)
        with self.assertRaisesRegex(ReleaseIdentityError, "names no exact engine commit"):
            self.register(b, phase="completion")

    def test_an_ordinary_retry_registers_its_completion(self) -> None:
        b = self.completed(producer=CURRENT)
        self.assertEqual(self.register(b, phase="completion")["observed"]["release_id"], "OGS-00042-completed")

    def test_a_newer_validator_alone_does_not_invalidate_the_build(self) -> None:
        b = self.completed(producer=CURRENT, validator=NEWER)
        written = self.register(b, phase="completion")
        self.assertEqual(written["validator"]["version"], f"opengwasdb@{NEWER}")

    def test_the_release_preflight_refuses_before_any_job_reuses_it(self) -> None:
        b = self.completed(producer=SUPERSEDED)
        with self.assertRaisesRegex(ReleaseIdentityError, "complete.json"):
            run.prepare_release_run(
                [(self.artifacts, b.store_id)], stamp="20261217T000000Z", completing={b.store_id}
            )

    def test_the_preflight_lets_a_forced_rebuild_replace_it(self) -> None:
        b = self.completed(producer=SUPERSEDED)
        run.prepare_release_run([(self.artifacts, b.store_id)], forced={b.store_id}, stamp="20261217T000000Z")

    def test_the_preflight_passes_an_ordinary_retry_and_published_output(self) -> None:
        b = self.completed(producer=CURRENT)
        run.prepare_release_run([(self.artifacts, b.store_id)], stamp="20261217T000000Z", completing={b.store_id})

    def test_published_output_by_an_older_engine_is_not_refused(self) -> None:
        # The build phase registered: its record is history, not a candidate for reuse.
        b = write_bundle(self.td, completes=False)
        write_records(b, self.artifacts, "build", producer=SUPERSEDED)
        fake_store(paths.partial_store_path(b.store_id, root=self.artifacts), "OGS-00042", "observed")
        with self.assertRaises(ReleaseIdentityError):
            self.register(b)
        write_records(b, self.artifacts, "build", producer=CURRENT)
        self.register(b)
        build = paths.record_path(b.store_id, "build", root=self.artifacts)
        record = json.loads(build.read_text())
        record["opengwasdb_rev"] = SUPERSEDED
        run.write_record_atomically(record, build)
        run.refuse_superseded_outputs([(self.artifacts, b.store_id)])

    def test_a_checkpoint_the_superseded_engine_started_is_not_resumed(self) -> None:
        b = write_bundle(self.td, completes=True)
        complete = next(step for step in plan(b, artifact_root=self.artifacts) if step.name == "complete")
        paths.completion_checkpoint_path(b.store_id, root=self.artifacts).mkdir(parents=True)
        run.write_record_atomically(
            {"planned_argv": list(complete.argv), "checkpoint": "x", "opengwasdb_rev": SUPERSEDED},
            paths.completion_start_path(b.store_id, root=self.artifacts),
        )
        with patch.object(engine, "executable_commit", return_value=SUPERSEDED), \
                patch.object(run, "get_opengwasdb_executable", return_value="/fake/bin/opengwasdb"):
            with self.assertRaisesRegex(ReleaseIdentityError, "superseded rule"):
                run.resume_argv_for_completion(complete, list(complete.argv), b.store_id, self.artifacts)


class TestRetryKeepsItsPinnedIdentities(Fixture):
    """An interrupted completion resumes under the identities it started with, and under no others."""

    def started(self, b: bundle.Bundle) -> Any:
        complete = next(step for step in plan(b, artifact_root=self.artifacts) if step.name == "complete")
        paths.completion_checkpoint_path(b.store_id, root=self.artifacts).mkdir(parents=True, exist_ok=True)
        run.write_record_atomically(
            {"planned_argv": list(complete.argv), "checkpoint": "x", "opengwasdb_rev": CURRENT},
            paths.completion_start_path(b.store_id, root=self.artifacts),
        )
        return complete

    def resume(self, b: bundle.Bundle) -> list[str]:
        complete = next(step for step in plan(self.reload(b), artifact_root=self.artifacts) if step.name == "complete")
        with patch.object(engine, "executable_commit", return_value=CURRENT), \
                patch.object(run, "get_opengwasdb_executable", return_value="/fake/bin/opengwasdb"):
            return run.resume_argv_for_completion(complete, list(complete.argv), b.store_id, self.artifacts)

    def test_a_retry_of_a_revision_resumes_its_checkpoint(self) -> None:
        b = write_bundle(self.td, completes=True, revision=2)
        self.started(b)
        self.assertEqual(self.resume(b)[1], "complete-dense-resume")

    def test_a_new_revision_does_not_resume_the_checkpoint_of_the_old_identity(self) -> None:
        b = write_bundle(self.td, completes=True)
        self.started(b)
        write_bundle(self.td, completes=True, revision=2)
        with self.assertRaisesRegex(run.ResumeRefusedError, "OGS-00042-r2-completed"):
            self.resume(b)

    def test_a_refused_publication_leaves_other_stores_alone(self) -> None:
        other = write_bundle(self.td, completes=False, store_id="OGS-00043")
        other_before = registered(other, release_id="OGS-00043")
        other_store = fake_store(paths.store_path("OGS-00043", root=self.artifacts), "OGS-00043", "other", "OGS-00043")
        b = write_bundle(self.td, completes=False)
        write_records(b, self.artifacts, "build")
        fake_store(paths.partial_store_path(b.store_id, root=self.artifacts), "OGS-00042", "new")
        registered(b, release_id="OGS-00042")

        with self.assertRaises(ReleaseIdentityError):
            self.register(b)

        self.assertEqual((other.root / "validation.yaml").read_bytes(), other_before)
        self.assertEqual((other_store / "data.bin").read_text(), "other")
        self.assertEqual(sorted(p.name for p in paths.store_dir("OGS-00043", root=self.artifacts).iterdir()),
                         ["records", "store.opengwasdb"])


class TestPinnedLookup(Fixture):
    """A pinned `(store_id, release_id)` reads its own release or refuses, through a cutover and a rollback."""

    def test_old_and_new_releases_resolve_apart_after_a_cutover(self) -> None:
        store = fake_store(paths.store_path(STORE_ID, root=self.artifacts), "OGS-00042-r2-completed", "new")
        old = fake_store(
            paths.replaced_dir(STORE_ID, "20261218T000000Z", root=self.artifacts) / "store.opengwasdb",
            "OGS-00042-completed", "old",
        )
        self.assertEqual(release_identity.resolve(STORE_ID, "OGS-00042-r2-completed", self.artifacts), store)
        self.assertEqual(release_identity.resolve(STORE_ID, "OGS-00042-completed", self.artifacts), old)

    def test_after_a_manual_rollback_each_pin_still_reads_its_own_release(self) -> None:
        live = paths.store_path(STORE_ID, root=self.artifacts)
        fake_store(live, "OGS-00042-r2-completed", "new")
        archive = paths.replaced_dir(STORE_ID, "20261218T000000Z", root=self.artifacts)
        fake_store(archive / "store.opengwasdb", "OGS-00042-completed", "old")
        # The operator swaps them back by hand (recovery is manual, ADR 0045 amendment).
        held = archive / "held"
        live.rename(held)
        (archive / "store.opengwasdb").rename(live)
        held.rename(archive / "store.opengwasdb")

        self.assertEqual(release_identity.resolve(STORE_ID, "OGS-00042-completed", self.artifacts), live)
        pinned_new = release_identity.resolve(STORE_ID, "OGS-00042-r2-completed", self.artifacts)
        self.assertEqual((pinned_new / "data.bin").read_text(), "new")

    def test_a_pin_no_store_reports_is_refused(self) -> None:
        fake_store(paths.store_path(STORE_ID, root=self.artifacts), "OGS-00042-r2-completed", "new")
        with self.assertRaisesRegex(ReleaseIdentityError, "does not resolve"):
            release_identity.resolve(STORE_ID, "OGS-00042-completed", self.artifacts)

    def test_two_stores_reporting_one_release_are_ambiguous(self) -> None:
        fake_store(paths.store_path(STORE_ID, root=self.artifacts), "OGS-00042-completed", "new")
        fake_store(
            paths.replaced_dir(STORE_ID, "20261218T000000Z", root=self.artifacts) / "store.opengwasdb",
            "OGS-00042-completed", "old",
        )
        with self.assertRaisesRegex(ReleaseIdentityError, "ambiguous"):
            release_identity.resolve(STORE_ID, "OGS-00042-completed", self.artifacts)

    def test_another_stores_tree_is_left_alone(self) -> None:
        other = fake_store(paths.store_path("OGS-00043", root=self.artifacts), "OGS-00043", "other", "OGS-00043")
        fake_store(paths.store_path(STORE_ID, root=self.artifacts), "OGS-00042", "mine")
        self.assertEqual(release_identity.resolve(STORE_ID, "OGS-00042", self.artifacts).parent.name, STORE_ID)
        self.assertEqual((other / "data.bin").read_text(), "other")


if __name__ == "__main__":
    unittest.main()
