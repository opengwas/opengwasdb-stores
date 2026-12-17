#!/usr/bin/env python3
"""Release identity: a changed build never claims a served `release_id` (#627).

Every fixture is synthetic and lives in its own temporary directory: a
registry, an artifact root and fake Store directories. No engine runs. Where
the engine's `info` is the evidence, `info_stub` answers for a fake Store from
the JSON file inside it, as the engine would from its manifest. Its
fingerprint, like the engine's (opengwasdb ADR 0112 §9), sees file sizes and
not their bytes. `--content-digest` and the producer receipt are interfaces
no engine offers yet (opengwas/opengwasdb#596): the stub refuses the flag, as
today's engine does, unless a test turns on the synthetic engine that offers
them.

Seams: `plan`, `register_release` and `complete_publication` (publication
and its recovery), `run.prepare_release_run`, `run.execute_step` and
`run.resume_argv_for_completion` (start, retry and resume), and the Analysis
Catalog's store rows read through `release_identity.resolve` (a pinned lookup).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from analysis_catalog import build as catalog_build
from ogstores import bundle, engine, paths, register, release_identity, run
from ogstores import store_info as store_info_module
from ogstores.plan import OBSERVED_VIEW_CHECK_STEP, plan
from ogstores.release_identity import ReleaseIdentityError

STORE_ID = "OGS-00042"
CURRENT = "a9e8bc825af692cdb5bb7cba39d56d11654fcebe"
NEWER = "b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0"
UNKNOWN = "0123456789abcdef0123456789abcdef01234567"
OLD = "45ea0397bbd368a30028227814b4e93f19693c8b"
SYNTHETIC_DIGEST = "synthetic-content-sha256"
CATALOG_COLUMNS = (
    "analysis_id", "stored_effect_scale", "sample_size_kind", "sample_size_scope", "sample_size",
    "original_effect_scale", "original_sd_method", "assigned_ancestry", "ancestry_assignment_method",
    "checksum", "checksum_algorithm", "source_file",
)


# -- a synthetic engine ------------------------------------------------------------------


class Engine:
    """What the stub engine offers: today's (no content digest), or a synthetic #596 one."""

    content_digest = False


def info_stub(argv: Any) -> subprocess.CompletedProcess[str]:
    """`opengwasdb info <store> --format json [--fingerprint] [--content-digest]` for a fake Store."""
    store = Path(argv[2])
    if "--content-digest" in argv and not Engine.content_digest:
        return subprocess.CompletedProcess(argv, 2, "", "No such option: --content-digest")
    try:
        payload = json.loads((store / "info.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 2, "", f"{store}: not a Store")
    data = (store / "data.bin").read_bytes()
    if "--fingerprint" in argv:  # sizes and metadata, never plane bytes
        payload["fingerprint"] = {"algorithm": "fixture-v1", "sha256": hashlib.sha256(
            f"{len(data)}:{json.dumps(payload, sort_keys=True)}".encode()).hexdigest()}
    if "--content-digest" in argv:
        payload["content_digest"] = {"algorithm": SYNTHETIC_DIGEST, "sha256": hashlib.sha256(data).hexdigest()}
    return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")


def store_digest(store: Path) -> dict[str, str]:
    return {"algorithm": SYNTHETIC_DIGEST, "sha256": hashlib.sha256((store / "data.bin").read_bytes()).hexdigest()}


def fake_store(path: Path, release_id: str, content: str, *, store_id: str = STORE_ID,
               dense: str | None = None, **info: Any) -> Path:
    """A fake Store whose `info` reports `release_id`; `dense` adds a Hybrid's Dense Component."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "info.json").write_text(
        json.dumps({"store_id": store_id, "release_id": release_id, **info}), encoding="utf-8")
    (path / "data.bin").write_text(content, encoding="utf-8")
    if dense is not None:
        fake_store(path / "dense", dense, content, store_id=f"{store_id}-dense")
    return path


# -- a synthetic registry ----------------------------------------------------------------


def write_bundle(root: Path, *, completes: bool, revision: Any = None, store_id: str = STORE_ID,
                 layout: str = "dense", build_options: dict[str, Any] | None = None,
                 complete_options: dict[str, Any] | None = None) -> bundle.Bundle:
    """A registry bundle, Observed-Only or completing its own Store, that the Analysis Catalog also reads."""
    stores, artifacts = root / "stores", root / "artifacts"
    (stores / store_id).mkdir(parents=True, exist_ok=True)
    (artifacts / store_id / "records").mkdir(parents=True, exist_ok=True)
    release = {
        "store_id": store_id, "label": "identity", "status": "validated", "access_posture": "public",
        "source_collection_id": "c", "association_coverage": "gwas", "derived_from": None,
        "created_at": "2026-12-17T00:00:00Z", "description": "fixture", "source_snapshot_id": "s",
        "release_kind": "pilot", "generator": {"commands": ["fixtures/generate.py"]},
    }
    hybrid = layout == "hybrid"
    build: dict[str, Any] = {
        "store_id": store_id, "layout": layout,
        "completion_state": "reference_completed" if completes else "observed_only",
        "post": {"top_hits": False, "rho": False, "overview": True, "validate": True},
        "build": {
            "command": "build-hybrid" if hybrid else "build-dense-vcf",
            "options": build_options or {"source-assembly": "hg38"},
        },
    }
    if completes:
        build["complete"] = {
            "command": "complete-hybrid" if hybrid else "complete-dense",
            "options": complete_options or {"ld-panel": "/data/ld", "ancestry": "EUR"},
        }
    if revision is not None:
        build[release_identity.REVISION_KEY] = revision
    (stores / store_id / "release.yaml").write_text(yaml.safe_dump(release), encoding="utf-8")
    (stores / store_id / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
    row = ["a1", "sd", "total", "analysis_level", "1000", "sd", "declared_standardised", "EUR", "af_assigned",
           "a" * 64, "sha256", "/x/a1.vcf.gz"]
    (stores / store_id / "analyses.tsv").write_text(
        "\t".join(CATALOG_COLUMNS) + "\n" + "\t".join(row) + "\n", encoding="utf-8")
    return bundle.load(store_id, registry_root=stores)


def step_of(b: bundle.Bundle, artifacts: Path, name: str) -> Any:
    return next(step for step in plan(b, artifact_root=artifacts) if step.name == name)


def write_records(b: bundle.Bundle, artifacts: Path, phase: str, *, producer: str = CURRENT,
                  validator: str | None = None, argv_extra: tuple[str, ...] = ()) -> None:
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
        producing = step.name in ("build", "complete")
        if producing:
            argv += list(argv_extra)
            stdout = json.dumps({"n_variants": 10, "n_analyses": 1, "format_version": "0.3.0"}) + "\n"
        elif step.name in ("validate", "completion-validate"):
            stdout = json.dumps({"errors": [], "ok": True, "warnings": []}) + "\n"
        elif step.name == OBSERVED_VIEW_CHECK_STEP:
            stdout = json.dumps({"seed": 20261021, "totals": {}, "failures": [], "passed": True}) + "\n"
        record: dict[str, Any] = {
            "step": step.name, "store_id": b.store_id, "exit_code": 0, "success": True,
            "start_time": "2026-12-17T00:00:00Z", "end_time": "2026-12-17T00:00:05Z", "elapsed_seconds": 5.0,
            "argv": argv, "planned_argv": list(step.argv),
            "inputs": [str(p) for p in step.inputs], "outputs": [str(p) for p in step.outputs],
            "opengwasdb_rev": producer if producing else (validator or producer),
            "opengwasdb_version": "0.35.0", "opengwasdb_executable": "/fake/bin/opengwasdb",
            "stdout": stdout, "stderr": "",
            "record_path": str(paths.record_path(b.store_id, step.name, root=artifacts)),
        }
        run.write_record_atomically(record, paths.record_path(b.store_id, step.name, root=artifacts))


def write_register(artifacts: Path, step: str, inputs: list[Path], *, success: bool = True) -> None:
    """A register record that verified `inputs`, or that failed while listing them."""
    run.write_record_atomically(
        {"step": step, "success": success, "exit_code": 0 if success else 1, "inputs": [str(p) for p in inputs]},
        paths.record_path(STORE_ID, step, root=artifacts))


def registered(b: bundle.Bundle, status: str = "passed", **blocks: Any) -> bytes:
    """Write `b`'s Validation Record as registry history, and return its bytes."""
    text = yaml.safe_dump({"status": status, **blocks})
    (b.root / "validation.yaml").write_text(text, encoding="utf-8")
    return text.encode()


def archive(artifacts: Path, stamp: str, record: dict[str, Any] | None, store: tuple[str, str] | None = None) -> Path:
    """An archived release under `replaced/<stamp>/`: its Validation Record and, optionally, its Store."""
    where = paths.replaced_dir(STORE_ID, stamp, root=artifacts)
    where.mkdir(parents=True)
    if record is not None:
        (where / "validation.yaml").write_text(yaml.safe_dump(record), encoding="utf-8")
    if store is not None:
        fake_store(where / "store.opengwasdb", *store)
    return where


def served_record(release_id: str, **blocks: Any) -> dict[str, Any]:
    return {"status": "passed", "observed": {"release_id": release_id}, **blocks}


def release_ids(steps: list[Any]) -> dict[str, list[str]]:
    return {s.name: release_identity.release_id_args(s.argv) for s in steps if "--release-id" in s.argv}


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.td = Path(self._tmp.name)
        self.artifacts = self.td / "artifacts"
        for patcher in (patch.object(store_info_module, "_default_runner", info_stub),
                        patch.object(Engine, "content_digest", False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def reload(self, b: bundle.Bundle) -> bundle.Bundle:
        return bundle.load(b.store_id, registry_root=self.td / "stores")

    def register(self, b: bundle.Bundle, **kwargs: Any) -> dict[str, Any]:
        return register.register_release(
            self.reload(b), registry_root=self.td / "stores", artifact_root=self.artifacts, **kwargs
        )

    def partial(self) -> Path:
        return paths.partial_store_path(STORE_ID, root=self.artifacts)

    def live(self) -> Path:
        return paths.store_path(STORE_ID, root=self.artifacts)

    def marker(self) -> Path:
        return paths.publication_marker(STORE_ID, root=self.artifacts)

    def assert_nothing_published(self, b: bundle.Bundle, record: bytes | None, live: str | None = None) -> None:
        validation = b.root / "validation.yaml"
        self.assertEqual(validation.read_bytes() if validation.exists() else None, record)
        self.assertEqual((self.live() / "data.bin").read_text() if self.live().exists() else None, live)
        self.assertTrue(self.partial().is_dir())
        self.assertFalse(self.marker().exists())


# -- plan --------------------------------------------------------------------------------


class TestPlanAllocatesIdentities(Fixture):
    """`plan` is the one place a release's `--release-id` comes from, and passes exactly one."""

    def test_a_first_release_keeps_the_identities_it_always_had(self) -> None:
        b = write_bundle(self.td, completes=True)
        self.assertEqual(release_ids(plan(b, artifact_root=self.artifacts)),
                         {"build": ["OGS-00042"], "complete": ["OGS-00042-completed"]})

    def test_a_declared_revision_gives_both_phases_fresh_identities(self) -> None:
        b = write_bundle(self.td, completes=True, revision=2)
        self.assertEqual(release_ids(plan(b, artifact_root=self.artifacts)),
                         {"build": ["OGS-00042-r2"], "complete": ["OGS-00042-r2-completed"]})

    def test_an_observed_only_rebuild_takes_its_revision(self) -> None:
        b = write_bundle(self.td, completes=False, revision=7)
        self.assertEqual(release_ids(plan(b, artifact_root=self.artifacts)), {"build": ["OGS-00042-r7"]})

    def test_a_revision_that_is_not_a_whole_number_above_one_is_refused(self) -> None:
        for bad in (1, 0, True, "2", 2.0):
            with self.subTest(bad=bad):
                b = write_bundle(self.td, completes=True, revision=bad)
                with self.assertRaisesRegex(ValueError, "release_revision"):
                    plan(b, artifact_root=self.artifacts)

    def test_a_recipe_cannot_pass_a_second_release_id(self) -> None:
        for kwargs in ({"build_options": {"source-assembly": "hg38", "release-id": "OGS-00042"}},
                       {"complete_options": {"ancestry": "EUR", "--release-id=OGS-00042-completed": True}}):
            with self.subTest(options=list(kwargs)):
                b = write_bundle(self.td, completes=True, revision=2, **kwargs)
                with self.assertRaisesRegex(ValueError, "must not set .*release.id"):
                    plan(b, artifact_root=self.artifacts)


# -- register: identity agreement --------------------------------------------------------


class TestRegisterVerifiesTheActualIdentity(Fixture):
    """The Store published is the one the plan and its record name, as the engine reports it."""

    def staged(self, *, reports: str = "OGS-00042-r2", content: str = "new", **kwargs: Any) -> bundle.Bundle:
        b = write_bundle(self.td, completes=False, revision=2)
        write_records(b, self.artifacts, "build", **kwargs)
        fake_store(self.partial(), reports, content)
        return b

    def test_a_declared_revision_publishes_and_records_the_id_the_engine_reports(self) -> None:
        b = self.staged()
        record = self.register(b)
        self.assertEqual(record["observed"]["release_id"], "OGS-00042-r2")
        self.assertEqual((self.live() / "data.bin").read_text(), "new")

    def test_a_candidate_reporting_another_release_id_is_not_published(self) -> None:
        # The review's repro: the engine wrote OGS-00042 while the plan said OGS-00042-r2.
        b = self.staged(reports="OGS-00042")
        with self.assertRaisesRegex(register.RegisterError, "reports release_id 'OGS-00042'"):
            self.register(b)
        self.assert_nothing_published(b, None)

    def test_a_record_that_ran_with_a_second_release_id_is_not_published(self) -> None:
        b = self.staged(argv_extra=("--release-id", "OGS-00042"))
        with self.assertRaisesRegex(register.RegisterError, "drifted"):
            self.register(b)
        self.assert_nothing_published(b, None)
        record = run.read_record(paths.record_path(STORE_ID, "build", root=self.artifacts))
        with self.assertRaisesRegex(ReleaseIdentityError, r"--release-id \['OGS-00042-r2', 'OGS-00042'\]"):
            release_identity.verify_candidate(self.reload(b), "build", self.partial(), record)

    def test_a_candidate_of_another_store_is_not_published(self) -> None:
        b = self.staged()
        fake_store(self.partial(), "OGS-00042-r2", "new", store_id="OGS-00043")
        with self.assertRaisesRegex(register.RegisterError, "store_id 'OGS-00043'"):
            self.register(b)
        self.assert_nothing_published(b, None)

    def test_a_candidate_whose_engine_reports_no_fingerprint_is_not_published(self) -> None:
        b = self.staged()

        def no_fingerprint(argv: Any) -> subprocess.CompletedProcess[str]:
            payload = {"store_id": STORE_ID, "release_id": "OGS-00042-r2"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        with patch.object(store_info_module, "_default_runner", no_fingerprint):
            with self.assertRaisesRegex(register.RegisterError, "no content fingerprint"):
                self.register(b)
        self.assert_nothing_published(b, None)

    def test_a_hybrid_whose_dense_component_disagrees_is_not_published(self) -> None:
        b = write_bundle(self.td, completes=False, layout="hybrid", revision=2,
                         build_options={"source-assembly": "hg38", "variant-reference": "/data/v.txt.gz"})
        write_records(b, self.artifacts, "build")
        fake_store(self.partial(), "OGS-00042-r2", "new", dense="OGS-00042")
        with self.assertRaisesRegex(register.RegisterError, "Dense Component with release_id 'OGS-00042'"):
            self.register(b)
        self.assert_nothing_published(b, None)
        fake_store(self.partial(), "OGS-00042-r2", "new", dense="OGS-00042-r2")
        self.assertEqual(self.register(b)["observed"]["release_id"], "OGS-00042-r2")


# -- register: collision -----------------------------------------------------------------


class TestRegisterRefusesAServedIdentity(Fixture):
    """No content claims a `release_id` the Store has served; it is refused before anything is replaced."""

    def staged(self, *, completes: bool = False, revision: Any = None, content: str = "new") -> bundle.Bundle:
        b = write_bundle(self.td, completes=completes, revision=revision)
        write_records(b, self.artifacts, "build")
        fake_store(self.partial(), release_identity.release_id(b, completed=False), content)
        return b

    def test_a_staging_root_cannot_publish_a_registered_release_id_again(self) -> None:
        b = self.staged(completes=True)
        before = registered(b, observed={"completion_state": "reference_completed"})
        with self.assertRaisesRegex(register.RegisterError, "as release OGS-00042: .*already served.*release_revision: 2"):
            self.register(b)
        self.assert_nothing_published(b, before)

    def test_unchanged_content_is_no_exception(self) -> None:
        # The engine's fingerprint sees sizes, not bytes, so "the same content" cannot be shown.
        b = self.staged(content="same")
        fake_store(self.live(), "OGS-00042", "same")
        before = registered(b, observed={"release_id": "OGS-00042"})
        with self.assertRaisesRegex(register.RegisterError, "already served"):
            self.register(b, force=True)
        self.assert_nothing_published(b, before, live="same")

    def test_an_archive_without_its_record_refuses_instead_of_freeing_its_ids(self) -> None:
        b = self.staged(revision=2)
        archive(self.artifacts, "20261201T000000Z", None, store=("OGS-00042-r2", "old"))
        with self.assertRaisesRegex(register.RegisterError, "no readable validation.yaml"):
            self.register(b)
        self.assert_nothing_published(b, None)

    def test_an_archived_store_claims_the_id_it_reports(self) -> None:
        b = self.staged(revision=2)
        archive(self.artifacts, "20261201T000000Z", served_record("OGS-00042"), store=("OGS-00042-r2", "old"))
        with self.assertRaisesRegex(register.RegisterError, "archived in .*store.opengwasdb"):
            self.register(b)
        self.assert_nothing_published(b, None)

    def test_a_rewrite_and_an_increment_claim_the_ids_they_record(self) -> None:
        for block in ({"rewrite": {"release_id": "OGS-00042-r3", "source_release_id": "OGS-00042"}},
                      {"increments": [{"release_id": "OGS-00042-r3", "source_release_id": "OGS-00042"}]}):
            with self.subTest(block=list(block)):
                b = self.staged(revision=3)
                # No observed.release_id: inference alone would say OGS-00042 and free -r3.
                registered(b, observed={"completion_state": "observed_only"}, **block)
                with self.assertRaisesRegex(register.RegisterError, "as release OGS-00042-r3: .*already served"):
                    self.register(b)

    def test_a_candidate_record_served_nothing(self) -> None:
        b = self.staged()
        registered(b, status="candidate", observed={"release_id": "OGS-00042"})
        self.assertEqual(self.register(b)["observed"]["release_id"], "OGS-00042")

    def test_an_observed_only_record_from_before_627_claims_the_store_id(self) -> None:
        b = self.staged()
        registered(b, observed={"completion_state": "observed_only"})
        with self.assertRaisesRegex(register.RegisterError, "as release OGS-00042: .*already served"):
            self.register(b)

    def test_the_completion_phase_follows_its_own_build_phase(self) -> None:
        b = write_bundle(self.td, completes=True, revision=2)
        fake_store(self.live(), "OGS-00042-r2", "built")
        registered(b, observed={"release_id": "OGS-00042-r2", "completion_state": "observed_only"})
        write_records(b, self.artifacts, "build")
        write_register(self.artifacts, "register", [
            paths.record_path(STORE_ID, s.name, root=self.artifacts)
            for s in plan(b, artifact_root=self.artifacts) if s.phase == "build"])
        write_records(b, self.artifacts, "completion")
        fake_store(self.partial(), "OGS-00042-r2-completed", "completed")
        record = self.register(b, phase="completion")
        self.assertEqual(record["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_a_refused_publication_leaves_other_stores_alone(self) -> None:
        other = write_bundle(self.td, completes=False, store_id="OGS-00043")
        other_before = registered(other, observed={"release_id": "OGS-00043"})
        b = self.staged()
        before = registered(b, observed={"release_id": "OGS-00042"})
        with self.assertRaises(register.RegisterError):
            self.register(b)
        self.assertEqual((other.root / "validation.yaml").read_bytes(), other_before)
        self.assertEqual((b.root / "validation.yaml").read_bytes(), before)


# -- recovery ----------------------------------------------------------------------------


class TestRecoveryPublishesOnlyTheVerifiedStore(Fixture):
    """An interrupted publication is finished only for the Store its marker verified."""

    def interrupted(self) -> bundle.Bundle:
        b = write_bundle(self.td, completes=False, revision=2)
        write_records(b, self.artifacts, "build")
        fake_store(self.partial(), "OGS-00042-r2", "verified")
        # The marker is written; the process stops before it publishes anything.
        with patch.object(register, "complete_publication", return_value=None):
            self.register(b)
        self.assertTrue(self.marker().is_file())
        self.assertFalse(self.live().exists())
        return b

    def test_an_untouched_staged_store_is_published(self) -> None:
        self.interrupted()
        register.complete_publication(STORE_ID, self.artifacts)
        self.assertEqual((self.live() / "data.bin").read_text(), "verified")

    def test_a_substituted_staged_store_is_kept_with_its_marker(self) -> None:
        for reports, content in (("OGS-00042", "verified"), ("OGS-00042-r2", "substituted, longer")):
            with self.subTest(reports=reports, content=content):
                self.setUp()
                self.interrupted()
                fake_store(self.partial(), reports, content)
                with self.assertRaisesRegex(register.PublicationError, "not the Store the marker verified"):
                    register.complete_publication(STORE_ID, self.artifacts)
                self.assertFalse(self.live().exists())
                self.assertTrue(self.marker().is_file())

    def test_a_marker_from_before_627_is_left_for_an_operator(self) -> None:
        self.interrupted()
        marker = json.loads(self.marker().read_text())
        del marker["identity"]
        self.marker().write_text(json.dumps(marker))
        with self.assertRaisesRegex(register.PublicationError, "records no verified identity"):
            register.complete_publication(STORE_ID, self.artifacts)
        self.assertFalse(self.live().exists())


# -- Hybrid completion: positive producer evidence --------------------------------------


class HybridCompletion(Fixture):
    """A Hybrid completing its own Store, whose build phase is published and registered."""

    def setUp(self) -> None:
        super().setUp()
        self.b = write_bundle(
            self.td, completes=True, layout="hybrid", revision=2,
            build_options={"source-assembly": "hg38", "variant-reference": "/data/v.txt.gz"},
            complete_options={"ld-panel": "/data/ld", "ancestry": "EUR", "max-components": 200})
        self.source = fake_store(self.live(), "OGS-00042-r2", "built", dense="OGS-00042-r2")
        registered(self.b, observed={"release_id": "OGS-00042-r2", "completion_state": "observed_only"})
        write_records(self.b, self.artifacts, "build")
        write_register(self.artifacts, "register", [
            paths.record_path(STORE_ID, s.name, root=self.artifacts)
            for s in plan(self.b, artifact_root=self.artifacts) if s.phase == "build"])

    def complete(self, *, producer: str = CURRENT, validator: str | None = None, start: bool = True,
                 receipt: dict[str, Any] | None = None, output: str = "completed") -> None:
        """The completion's records, and a staged Store carrying the receipt a #596 engine would write."""
        write_records(self.b, self.artifacts, "completion", producer=producer, validator=validator)
        record_p = paths.record_path(STORE_ID, "complete", root=self.artifacts)
        record = run.read_record(record_p)
        inputs = [{"path": p, "digest": store_digest(Path(p))} for p in record["inputs"]]
        if start:
            record["start"] = {"planned_argv": record["planned_argv"], "checkpoint": "x",
                               "opengwasdb_rev": producer, "inputs": inputs}
        run.write_record_atomically(record, record_p)
        stated = {"rule": release_identity.REFERENCE_N_RULE, "engine_commit": producer,
                  "argv": record["argv"][1:], "inputs": inputs,
                  "output": {"algorithm": SYNTHETIC_DIGEST, "sha256": hashlib.sha256(output.encode()).hexdigest()}}
        stated.update(receipt or {})
        fake_store(self.partial(), "OGS-00042-r2-completed", output, dense="OGS-00042-r2-completed",
                   provenance={"source_release_id": "OGS-00042-r2", release_identity.RECEIPT_KEY: stated})

    def reviewed(self, *commits: str) -> Any:
        return patch.dict(release_identity.REVIEWED_PRODUCERS, {release_identity.REFERENCE_N_RULE: frozenset(commits)})

    def register_completion(self) -> dict[str, Any]:
        return self.register(self.b, phase="completion")

    def assert_refused(self, pattern: str, live: str = "built") -> None:
        before = (self.b.root / "validation.yaml").read_bytes()
        with self.assertRaisesRegex(register.RegisterError, pattern):
            self.register_completion()
        self.assertEqual((self.b.root / "validation.yaml").read_bytes(), before)
        self.assertEqual((self.live() / "data.bin").read_text(), live)
        self.assertTrue(self.partial().is_dir())
        self.assertFalse(self.marker().exists())


class TestHybridCompletionNeedsPositiveEvidence(HybridCompletion):
    """No engine is reviewed for the ruled rule yet, so every Hybrid completion refuses, naming #596."""

    def test_no_engine_is_reviewed_for_the_rule_yet(self) -> None:
        self.assertEqual(dict(release_identity.REVIEWED_PRODUCERS), {release_identity.REFERENCE_N_RULE: frozenset()})

    def test_an_unknown_old_or_current_engine_is_refused_whatever_it_claims(self) -> None:
        for producer in (UNKNOWN, OLD, CURRENT):
            with self.subTest(producer=producer):
                self.complete(producer=producer)
                self.assert_refused(f"opengwasdb {producer} is not an engine reviewed.*#596")

    def test_todays_engine_gives_no_content_digest_even_for_a_reviewed_commit(self) -> None:
        self.complete()
        with self.reviewed(CURRENT):
            self.assert_refused("no content digest.*#596")


class TestHybridCompletionEvidence(HybridCompletion):
    """With a synthetic #596 engine every piece of evidence must hold, and a compatible retry passes."""

    def setUp(self) -> None:
        super().setUp()
        Engine.content_digest = True
        reviewed = self.reviewed(CURRENT)
        reviewed.start()
        self.addCleanup(reviewed.stop)

    def test_a_compatible_completion_publishes_under_its_fresh_identity(self) -> None:
        self.complete()
        self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual((self.live() / "data.bin").read_text(), "completed")

    def test_a_newer_validator_does_not_matter(self) -> None:
        self.complete(validator=NEWER)
        self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_an_unreviewed_producer_is_refused(self) -> None:
        self.complete(producer=NEWER)
        self.assert_refused(f"opengwasdb {NEWER} is not an engine reviewed")

    def test_a_receipt_of_another_rule_or_engine_is_refused(self) -> None:
        for receipt in ({"rule": "opengwasdb.completion.reference-n.max-reported"}, {"engine_commit": OLD}):
            with self.subTest(receipt=receipt):
                self.complete(receipt=receipt)
                self.assert_refused("its receipt names rule")

    def test_a_receipt_of_another_configuration_is_refused(self) -> None:
        self.complete(receipt={"argv": ["complete-hybrid", "--max-components", "500"]})
        self.assert_refused("another configuration")

    def test_a_missing_start_record_is_refused(self) -> None:
        self.complete(start=False)
        self.assert_refused("no start record")

    def test_a_store_without_a_receipt_is_refused(self) -> None:
        self.complete()
        info = json.loads((self.partial() / "info.json").read_text())
        del info["provenance"][release_identity.RECEIPT_KEY]
        (self.partial() / "info.json").write_text(json.dumps(info))
        self.assert_refused("carries no producer receipt")

    def test_a_substituted_output_is_refused(self) -> None:
        self.complete()
        (self.partial() / "data.bin").write_text("completeD")  # same size: the fingerprint cannot see it
        self.assert_refused("content now differs from the output its receipt names")

    def test_changed_source_bytes_at_the_same_path_are_refused(self) -> None:
        self.complete()
        (self.source / "data.bin").write_text("BUILT")
        self.assert_refused("does not name exactly the inputs", live="BUILT")

    def test_a_wrong_lineage_is_refused(self) -> None:
        self.complete()
        info = json.loads((self.partial() / "info.json").read_text())
        info["provenance"]["source_release_id"] = "OGS-00042"
        (self.partial() / "info.json").write_text(json.dumps(info))
        self.assert_refused("lineage source_release_id 'OGS-00042'")


class TestHybridCompletionPreflightAndStart(HybridCompletion):
    """The release's preflight and the step's start refuse an unevidenced Hybrid completion, deleting nothing."""

    def prepare(self, forced: frozenset[str] = frozenset()) -> None:
        run.prepare_release_run([(self.artifacts, STORE_ID)], forced=forced, completing={STORE_ID})

    def complete_record(self) -> Path:
        return paths.record_path(STORE_ID, "complete", root=self.artifacts)

    def test_a_stale_staged_completion_is_refused_before_any_job_reuses_it(self) -> None:
        self.complete(producer=UNKNOWN)
        with self.assertRaisesRegex(ReleaseIdentityError, "not an engine reviewed"):
            self.prepare()
        self.assertEqual((self.partial() / "data.bin").read_text(), "completed")

    def test_a_failed_register_listing_the_record_verifies_nothing(self) -> None:
        self.complete(producer=UNKNOWN)
        for failed in ({"success": False, "exit_code": 0}, {"success": True, "exit_code": 1}):
            with self.subTest(**failed):
                run.write_record_atomically({"step": "completion-register", **failed,
                                             "inputs": [str(self.complete_record())]},
                                            paths.record_path(STORE_ID, "completion-register", root=self.artifacts))
                with self.assertRaisesRegex(ReleaseIdentityError, "not an engine reviewed"):
                    self.prepare()

    def test_a_register_listing_another_record_of_that_name_verifies_nothing(self) -> None:
        self.complete(producer=UNKNOWN)
        write_register(self.artifacts, "completion-register", [self.td / "elsewhere" / "complete.json"])
        with self.assertRaisesRegex(ReleaseIdentityError, "not an engine reviewed"):
            self.prepare()

    def test_a_forced_rebuild_passes(self) -> None:
        self.complete(producer=UNKNOWN)
        self.prepare(forced=frozenset({STORE_ID}))

    def test_output_a_successful_register_verified_passes(self) -> None:
        self.complete(producer=UNKNOWN)
        write_register(self.artifacts, "completion-register", [self.complete_record()])
        self.prepare()

    def test_an_observed_only_release_is_not_affected(self) -> None:
        other = write_bundle(self.td, completes=False, store_id="OGS-00043")
        write_records(other, self.artifacts, "build", producer=UNKNOWN)
        run.prepare_release_run([(self.artifacts, "OGS-00043")])

    def test_the_step_refuses_to_start_and_keeps_the_staged_store(self) -> None:
        self.complete(producer=UNKNOWN)
        complete = step_of(self.b, self.artifacts, "complete")
        with patch.object(run, "get_opengwasdb_revision", return_value=UNKNOWN), \
                patch.object(run, "get_opengwasdb_executable", return_value="/fake/bin/opengwasdb"):
            with self.assertRaisesRegex(ReleaseIdentityError, "Cannot start OGS-00042's complete-hybrid"):
                run.execute_step(complete, bundle=self.reload(self.b), artifact_root=self.artifacts)
        self.assertEqual((self.partial() / "data.bin").read_text(), "completed")
        self.assertFalse(paths.completion_start_path(STORE_ID, root=self.artifacts).exists())


# -- Dense resume: same argv is not same data -------------------------------------------


class TestDenseResumeNeedsItsInputs(Fixture):
    """An interrupted `complete-dense` resumes only on the input content it started from."""

    def setUp(self) -> None:
        super().setUp()
        self.b = write_bundle(self.td, completes=True, revision=2)
        self.source = fake_store(self.live(), "OGS-00042-r2", "built")
        self.step = step_of(self.b, self.artifacts, "complete")
        paths.completion_checkpoint_path(STORE_ID, root=self.artifacts).mkdir(parents=True)

    def start(self, inputs: dict[str, Any]) -> None:
        run.write_record_atomically(
            {"planned_argv": list(self.step.argv), "checkpoint": "x", "opengwasdb_rev": CURRENT, **inputs},
            paths.completion_start_path(STORE_ID, root=self.artifacts))

    def resume(self) -> list[str]:
        with patch.object(engine, "executable_commit", return_value=CURRENT), \
                patch.object(run, "get_opengwasdb_executable", return_value="/fake/bin/opengwasdb"):
            return run.resume_argv_for_completion(self.step, list(self.step.argv), STORE_ID, self.artifacts)

    def test_unchanged_inputs_resume(self) -> None:
        Engine.content_digest = True
        self.start({"inputs": [{"path": str(self.live()), "digest": store_digest(self.live())}]})
        self.assertEqual(self.resume()[1], "complete-dense-resume")

    def test_changed_source_bytes_at_the_same_path_refuse(self) -> None:
        Engine.content_digest = True
        self.start({"inputs": [{"path": str(self.live()), "digest": store_digest(self.live())}]})
        (self.source / "data.bin").write_text("BUILT")
        with self.assertRaisesRegex(run.ResumeRefusedError, "not the content it started from"):
            self.resume()
        self.assertTrue(paths.completion_checkpoint_path(STORE_ID, root=self.artifacts).is_dir())

    def test_a_start_that_could_not_name_its_inputs_refuses_without_suggesting_deletion(self) -> None:
        for started in ({}, {"inputs": None, "inputs_unverified": "no content digest"}):
            with self.subTest(started=started):
                self.start(started)
                with self.assertRaises(run.ResumeRefusedError) as refused:
                    self.resume()
                self.assertIn("checkpoint is kept", str(refused.exception))
                self.assertNotIn("force", str(refused.exception))
                self.assertTrue(paths.completion_checkpoint_path(STORE_ID, root=self.artifacts).is_dir())

    def test_todays_engine_cannot_name_a_store_input(self) -> None:
        with self.assertRaisesRegex(ReleaseIdentityError, "#596"):
            release_identity.input_evidence(self.step.inputs)

    def test_a_file_input_is_named_by_its_bytes_not_its_name_or_time(self) -> None:
        reference = self.td / "panel.txt"
        reference.write_text("abc")
        before = release_identity.input_evidence([reference])
        os.utime(reference, (0, 0))
        self.assertEqual(release_identity.input_evidence([reference]), before)
        reference.write_text("abd")
        self.assertNotEqual(release_identity.input_evidence([reference]), before)


# -- the pinned lookup, from the Analysis Catalog ----------------------------------------


class TestPinnedLookupFromTheCatalog(Fixture):
    """A reader pins the catalogue's `(store_id, release_id)` and reads that release or nothing."""

    def catalog_pin(self) -> str:
        """Build the catalogue for the registry as it stands, and read the Store's pinned release from it."""
        catalog_root = self.td / "catalog-root"
        catalog_build.build_catalog(self.td / "stores", catalog_root, renderer=lambda _version: None)
        connection = sqlite3.connect(catalog_root / "catalog" / "current" / "catalog.sqlite")
        try:
            [(pin,)] = connection.execute("SELECT release_id FROM stores WHERE store_id = ?", (STORE_ID,)).fetchall()
        finally:
            connection.close()
        return pin

    def served(self, release_id: str, **blocks: Any) -> bundle.Bundle:
        b = write_bundle(self.td, completes=False)
        registered(b, observed={"release_id": release_id, "completion_state": "observed_only",
                                "n_analyses": 1, "n_variants": 10}, **blocks)
        return self.reload(b)

    def test_a_cutover_keeps_the_old_pin_on_its_archived_release(self) -> None:
        self.served("OGS-00042")
        old_pin = self.catalog_pin()
        old = archive(self.artifacts, "20261217T000000Z", served_record("OGS-00042"), store=("OGS-00042", "old"))
        fake_store(self.live(), "OGS-00042-r2", "new")
        b = self.served("OGS-00042-r2")
        new_pin = self.catalog_pin()
        self.assertEqual((old_pin, new_pin), ("OGS-00042", "OGS-00042-r2"))
        self.assertEqual(release_identity.resolve(b, new_pin, self.artifacts), self.live())
        self.assertEqual(release_identity.resolve(b, old_pin, self.artifacts), old / "store.opengwasdb")

    def test_a_retry_that_has_not_published_leaves_the_pin_on_the_live_release(self) -> None:
        b = self.served("OGS-00042")
        fake_store(self.live(), "OGS-00042", "old")
        fake_store(self.partial(), "OGS-00042-r2", "staged")
        self.assertEqual(release_identity.resolve(b, self.catalog_pin(), self.artifacts), self.live())
        with self.assertRaisesRegex(ReleaseIdentityError, "does not resolve"):
            release_identity.resolve(b, "OGS-00042-r2", self.artifacts)

    def test_an_in_place_addition_keeps_its_pin_on_the_live_state(self) -> None:
        earlier = archive(self.artifacts, "20261216T000000Z", served_record("OGS-00042"),
                          store=("OGS-00042", "before-addition"))
        b = self.served("OGS-00042", post_additions=[{"release_id": "OGS-00042", "replaced_archive": str(earlier)}])
        fake_store(self.live(), "OGS-00042", "after-addition")
        self.assertEqual(release_identity.resolve(b, self.catalog_pin(), self.artifacts), self.live())

    def test_an_archived_addition_resolves_to_its_later_state(self) -> None:
        earlier = archive(self.artifacts, "20261216T000000Z", served_record("OGS-00042"),
                          store=("OGS-00042", "before-addition"))
        later = archive(self.artifacts, "20261217T000000Z", served_record(
            "OGS-00042", post_additions=[{"release_id": "OGS-00042", "replaced_archive": str(earlier)}]),
            store=("OGS-00042", "after-addition"))
        b = self.served("OGS-00042-r2")
        fake_store(self.live(), "OGS-00042-r2", "new")
        self.assertEqual(release_identity.resolve(b, "OGS-00042", self.artifacts), later / "store.opengwasdb")

    def test_two_unrelated_stores_reporting_one_pin_refuse(self) -> None:
        for stamp in ("20261216T000000Z", "20261217T000000Z"):
            archive(self.artifacts, stamp, served_record("OGS-00042"), store=("OGS-00042", stamp))
        b = self.served("OGS-00042-r2")
        fake_store(self.live(), "OGS-00042-r2", "new")
        with self.assertRaisesRegex(ReleaseIdentityError, "ambiguous"):
            release_identity.resolve(b, "OGS-00042", self.artifacts)

    def test_a_refused_publication_leaves_the_catalogue_rows_of_other_stores(self) -> None:
        other = write_bundle(self.td, completes=False, store_id="OGS-00043")
        registered(other, observed={"release_id": "OGS-00043-r4", "n_analyses": 1, "n_variants": 10})
        b = self.served("OGS-00042")
        write_records(b, self.artifacts, "build")
        fake_store(self.partial(), "OGS-00042", "new")
        with self.assertRaises(register.RegisterError):
            self.register(b)
        self.assertEqual(self.catalog_pin(), "OGS-00042")
        connection = sqlite3.connect(self.td / "catalog-root" / "catalog" / "current" / "catalog.sqlite")
        try:
            rows = connection.execute("SELECT store_id, release_id FROM stores ORDER BY store_id").fetchall()
        finally:
            connection.close()
        self.assertEqual(rows, [("OGS-00042", "OGS-00042"), ("OGS-00043", "OGS-00043-r4")])


if __name__ == "__main__":
    unittest.main()
