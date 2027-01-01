#!/usr/bin/env python3
"""Release identity: a changed build never claims a served `release_id` (#627).

Every fixture is synthetic and lives in its own temporary directory: a
registry, an artifact root and fake Store directories. No engine runs. Where
the engine's `info` is the evidence, `info_stub` answers for a fake Store from
the JSON file inside it, as the engine would from its manifest. Its
fingerprint, like the engine's (opengwasdb ADR 0112 §9), sees file sizes and
not their bytes. `--content-digest` is the opt-in digest of every byte paired
with this change in the engine (opengwasdb #579): the stub refuses the flag, as
today's pinned engine does, unless a test turns on the engine that offers it,
and then answers in its contract's form. The completion sequence runs through
`run.execute_step` under a fake `opengwasdb` on PATH (`FAKE_ENGINE`).

Seams: `plan`, `register_release` and `complete_publication` (publication
and its recovery), `run.prepare_release_run`, `run.execute_step` and
`run.resume_argv_for_completion` (start, retry and resume), and the Analysis
Catalog's store rows read through `release_identity.read_pinned` (a pinned lookup).
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from contextlib import redirect_stderr
from typing import Any
from unittest.mock import patch

import yaml

from analysis_catalog import build as catalog_build
from ogstores import bundle, engine, licences, manifest, paths, register, release, release_identity, resources, run
from ogstores import store_info as store_info_module
from ogstores.plan import OBSERVED_VIEW_CHECK_STEP, plan
from ogstores.release_identity import ReleaseIdentityError

STORE_ID = "OGS-00042"
CURRENT = "a9e8bc825af692cdb5bb7cba39d56d11654fcebe"
NEWER = "b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0"
UNKNOWN = "0123456789abcdef0123456789abcdef01234567"
OLD = "45ea0397bbd368a30028227814b4e93f19693c8b"
SYNTHETIC_DIGEST = "opengwasdb-store-content-sha256-v1"
CATALOG_COLUMNS = (
    "analysis_id", "stored_effect_scale", "sample_size_kind", "sample_size_scope", "sample_size",
    "original_effect_scale", "original_sd_method", "assigned_ancestry", "ancestry_assignment_method",
    "checksum", "checksum_algorithm", "source_file",
)


# -- a synthetic engine ------------------------------------------------------------------



def ensure_licence_tables(registry: Path) -> None:
    """A fixture registry's licence tables, unless it has its own: the repository's terms and one
    collection that describes none of its studies. No tables is an error, never no licence (#647)."""
    directory = licences.directory_of_registry(registry)
    if directory.is_dir():
        return
    directory.mkdir(parents=True)
    shutil.copy(licences.directory(Path(__file__).resolve().parents[2]) / licences.TERMS_FILE, directory)
    (directory / licences.COLLECTIONS_FILE).write_text(
        "source_collection_id\tblanket_license\tnote\nfixture-collection\t\tdescribes no fixture study\n")
    terms = licences.read_terms(directory / licences.TERMS_FILE)["CC0-1.0"]
    licences.write_study_table(directory / "fixture-collection.tsv", [licences.StudyLicence(
        "fixture-no-such-study", "CC0-1.0", terms.url, "https://example.org", "2026-12-28",
        terms.commercial_use, terms.share_adaptations, "", "")])

class Engine:
    """What the stub engine offers: the locked one, with the content digest, or an older one without it."""

    content_digest = True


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
                 complete_options: dict[str, Any] | None = None, post: dict[str, Any] | None = None,
                 derived_from: str | None = None) -> bundle.Bundle:
    """A registry bundle, Observed-Only or completing its own Store, that the Analysis Catalog also reads.

    With `derived_from` it is a two-id child instead: it completes that parent's Store, and builds nothing.
    """
    stores, artifacts = root / "stores", root / "artifacts"
    (stores / store_id).mkdir(parents=True, exist_ok=True)
    (artifacts / store_id / "records").mkdir(parents=True, exist_ok=True)
    release = {
        "store_id": store_id, "label": "identity", "status": "validated", "access_posture": "public",
        "source_collection_id": "c", "association_coverage": "gwas", "derived_from": derived_from,
        "created_at": "2026-12-17T00:00:00Z", "description": "fixture", "source_snapshot_id": "s",
        "release_kind": "pilot", "generator": {"commands": ["fixtures/generate.py"]},
    }
    hybrid = layout == "hybrid"
    build: dict[str, Any] = {
        "store_id": store_id, "layout": layout,
        "completion_state": "reference_completed" if completes else "observed_only",
        "post": {"top_hits": False, "rho": False, "overview": True, "validate": True, **(post or {})},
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
    if derived_from is not None:
        del build["build"]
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


def pinned_path(b: bundle.Bundle, pin: str, artifact_root: Path) -> Path:
    """Where a pinned read found its release; the path is only for asserting, once the read has ended."""
    with release_identity.read_pinned(b, pin, artifact_root) as store:
        return store


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.td = Path(self._tmp.name)
        self.artifacts = self.td / "artifacts"
        for patcher in (patch.object(store_info_module, "_default_runner", info_stub),
                        patch.object(Engine, "content_digest", True)):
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

    def serving(self, *, archived: str | None = None, live: str | None = None, record: dict | None = None) -> Path:
        """A synthetic serving deployment beside the staging roots, named as `release --stage` names it (#567)."""
        elsewhere = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(elsewhere.cleanup)
        serving = Path(elsewhere.name) / "serving"
        (serving / "stores" / STORE_ID).mkdir(parents=True)
        (serving / "artifacts" / STORE_ID).mkdir(parents=True)
        if record is not None:
            (serving / "stores" / STORE_ID / "validation.yaml").write_text(yaml.safe_dump(record))
        if live is not None:
            fake_store(paths.store_path(STORE_ID, root=serving / "artifacts"), live, "served")
        if archived is not None:
            where = paths.replaced_dir(STORE_ID, "20261201T000000Z", root=serving / "artifacts")
            where.mkdir(parents=True)
            (where / "validation.yaml").write_text(yaml.safe_dump(served_record(archived)))
            fake_store(where / "store.opengwasdb", archived, "archived")
        patcher = patch.dict(os.environ, {paths.SERVING_ARTIFACT_ROOT_ENV: str(serving / "artifacts"),
                                          paths.SERVING_REGISTRY_ROOT_ENV: str(serving / "stores")})
        patcher.start()
        self.addCleanup(patcher.stop)
        return serving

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

    def test_a_corrected_rebuild_needs_the_engines_digest_of_every_byte(self) -> None:
        # Without it the marker could only bind the fingerprint, which misses a same-size change.
        b = self.staged()
        Engine.content_digest = False
        with self.assertRaisesRegex(register.RegisterError, "content digest"):
            self.register(b)
        self.assert_nothing_published(b, None)
        Engine.content_digest = True
        self.register(b)
        self.assertEqual(json.loads(json.dumps(self.reload(b).validation))["observed"]["release_id"], "OGS-00042-r2")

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

    def test_a_record_that_does_not_say_plainly_that_it_succeeded_is_not_published(self) -> None:
        # An Observed-Only build has no evidence chain: register's own reading of the record decides.
        b = self.staged()
        validate = paths.record_path(STORE_ID, "validate", root=self.artifacts)
        record = run.read_record(validate)
        run.write_record_atomically({**record, "success": 1}, validate)
        with self.assertRaisesRegex(register.StepFailedError, "'validate' does not say plainly whether it succeeded"):
            self.register(b)
        self.assert_nothing_published(b, None)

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

    def generated(self, **blocks: Any) -> dict[str, Any]:
        """What `generate-candidate` writes: a passing verdict on the evidence, and no Store measured."""
        return {"status": "passed",
                "validator": {"name": "manifest_generation.generate_candidate", "version": None},
                "observed": dict.fromkeys(sorted(bundle.CANDIDATE_OBSERVED)),
                "checks": {"schema": "passed"}, **blocks}

    def test_a_generated_candidates_passing_record_served_nothing(self) -> None:
        for blocks in ({}, {"status": "passed_with_warnings"},
                       {"acceptance": {"completion_reference": {"blocks_completion": False}}}):
            with self.subTest(blocks=blocks):
                self.setUp()
                b = self.staged()
                registered(b, **self.generated(**blocks))
                self.assertEqual(self.register(b)["observed"]["release_id"], "OGS-00042")

    def test_a_record_that_states_a_store_is_never_a_candidates(self) -> None:
        nulls = dict.fromkeys(sorted(bundle.CANDIDATE_OBSERVED))
        for blocks in ({"observed": {**nulls, "n_analyses": 3}}, {"observed": {}}, {"observed": None},
                       {"observed": {**nulls, "release_id": "OGS-00042"}},
                       {"checks": {"store": "passed"}},
                       {"validator": {"name": "opengwasdb validate", "version": None}},
                       {"completion_state": "reference_completed"},
                       {"acceptance": {"recorded_at": "2026-12-01T00:00:00Z", "commit": "abc"}},
                       {"replaced": {"archive": "replaced/20261201T000000Z"}},
                       {"correction": {"release_id": "OGS-00042"}},
                       {"effect_scale_corrections": [{"analysis_id": "a"}]},
                       {"rewrite": {"release_id": "OGS-00042"}},
                       {"increments": [{"release_id": "OGS-00042"}]},
                       {"post_additions": [{"release_id": "OGS-00042"}]}):
            with self.subTest(blocks=blocks):
                self.setUp()
                b = self.staged()
                before = registered(b, **self.generated(**blocks))
                with self.assertRaisesRegex(register.RegisterError, "already served"):
                    self.register(b)
                self.assert_nothing_published(b, before)

    def test_the_live_store_claims_its_id_when_no_record_says_so(self) -> None:
        # The registry's record is missing, or only a candidate: the Store being served still says what it is.
        for record in (None, {"status": "candidate", "observed": {"release_id": "OGS-00042-r9"}}, self.generated()):
            with self.subTest(record=record):
                self.setUp()
                b = self.staged()
                fake_store(self.live(), "OGS-00042", "served")
                before = registered(b, **record) if record else None
                with self.assertRaisesRegex(register.RegisterError, r"as release OGS-00042: .*live at .*store\.opengwasdb"):
                    self.register(b, force=True)
                self.assert_nothing_published(b, before, live="served")

    def test_a_live_store_that_cannot_say_its_id_refuses(self) -> None:
        b = self.staged(revision=2)
        self.live().mkdir(parents=True)  # a Store directory `info` cannot read
        (self.live() / "data.bin").write_text("unreadable")
        with self.assertRaisesRegex(register.RegisterError, "live Store's identity"):
            self.register(b, force=True)
        self.assert_nothing_published(b, None, live="unreadable")
        fake_store(self.live(), "", "served")  # one that names no release_id
        with self.assertRaisesRegex(register.RegisterError, "reports no release_id for the live Store"):
            self.register(b, force=True)
        self.assert_nothing_published(b, None, live="served")

    def test_a_route_that_identified_the_live_store_itself_is_held_to_that_answer(self) -> None:
        # An Increment reads its parent with the engine it records, and passes that answer on.
        b = self.staged(revision=2)
        fake_store(self.live(), "unreadable by this engine", "served")
        with self.assertRaisesRegex(ReleaseIdentityError, "live at"):
            release_identity.require_unclaimed(self.reload(b), self.artifacts, "OGS-00042-r2",
                                               live={"release_id": "OGS-00042-r2"})
        release_identity.require_unclaimed(self.reload(b), self.artifacts, "OGS-00042-r2",
                                           live={"release_id": "OGS-00042"})
        with self.assertRaisesRegex(ReleaseIdentityError, "reports no release_id for the live Store"):
            release_identity.require_unclaimed(self.reload(b), self.artifacts, "OGS-00042-r2", live={})

    def test_staging_cannot_admit_an_id_the_serving_deployment_archived(self) -> None:
        # The staged registry holds a copied candidate record and no history of its own.
        b = self.staged(revision=2)
        registered(b, status="candidate", observed={"release_id": "OGS-00042-r3"})
        self.serving(archived="OGS-00042-r2", live="OGS-00042-r3", record=served_record("OGS-00042-r3"))
        with self.assertRaisesRegex(register.RegisterError,
                                    r"as release OGS-00042-r2: .*archived in .*serving.*release_revision: 4"):
            self.register(b)
        self.assert_nothing_published(b, registered(b, status="candidate", observed={"release_id": "OGS-00042-r3"}))
        # Every explicit publication route holds a staged candidate to the same history.
        for candidate in ("OGS-00042-r2", "OGS-00042-r3"):
            with self.assertRaisesRegex(ReleaseIdentityError, "serving"):
                release_identity.require_unclaimed(self.reload(b), self.artifacts, candidate,
                                                   live={"release_id": "OGS-00042-r9"})
        release_identity.require_unclaimed(self.reload(b), self.artifacts, "OGS-00042-r4")

    def test_staging_refuses_when_the_serving_history_cannot_be_read(self) -> None:
        b = self.staged(revision=2)
        serving = self.serving()
        shutil.rmtree(serving / "artifacts")
        with self.assertRaisesRegex(paths.StageIsolationError, "serving/artifacts must be an existing directory"):
            self.register(b)
        self.assert_nothing_published(b, None)
        with self.assertRaisesRegex(ReleaseIdentityError, "serving deployment.*cannot be read"):
            release_identity.require_unclaimed(self.reload(b), self.artifacts, "OGS-00042-r2")
        (serving / "artifacts").mkdir()
        (serving / "stores" / STORE_ID / "validation.yaml").write_text("- not a record\n")
        with self.assertRaisesRegex(register.RegisterError, "not a Validation Record"):
            self.register(b)
        self.assert_nothing_published(b, None)

    def test_a_live_store_of_another_release_leaves_a_fresh_id_free(self) -> None:
        b = self.staged(revision=2)
        fake_store(self.live(), "OGS-00042", "served")
        registered(b, observed={"release_id": "OGS-00042"})
        self.assertEqual(self.register(b, force=True)["observed"]["release_id"], "OGS-00042-r2")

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
        register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)
        self.assertEqual((self.live() / "data.bin").read_text(), "verified")

    def test_a_substituted_staged_store_is_kept_with_its_marker(self) -> None:
        for reports, content in (("OGS-00042", "verified"), ("OGS-00042-r2", "substituted, longer")):
            with self.subTest(reports=reports, content=content):
                self.setUp()
                self.interrupted()
                fake_store(self.partial(), reports, content)
                with self.assertRaisesRegex(register.PublicationError, "not the Store the marker verified"):
                    register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)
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


class Interrupted(Exception):
    """The process stops at a publication boundary, as a kill there leaves it."""


def interrupt_at(boundary: str) -> Any:
    """Patch the publication's fault boundaries so that the transaction stops at `boundary`."""
    def stop(name: str) -> None:
        if name == boundary:
            raise Interrupted(name)
    return patch.object(run, "fault_boundary", side_effect=stop)


class TestRecoveryAfterTheRename(Fixture):
    """A forced rebuild stops just after its staged Store was renamed into place (`store-published`).

    The registry still names the replaced release, which waits as `.backup`;
    meanwhile another Store publishes and the catalogue is rebuilt. Recovery
    is manual and confined to the interrupted Store (`complete_publication`):
    it reverifies the live Store against the marker before it writes any
    record, the shared catalogue is never moved back, and the old pin reads
    its archived release once recovered, or fails clearly before.
    """

    def setUp(self) -> None:
        super().setUp()
        Engine.content_digest = True  # the locked engine's digest binds a corrected rebuild's marker
        self.other = write_bundle(self.td, completes=False, store_id="OGS-00043")
        registered(self.other, observed={"release_id": "OGS-00043", "n_analyses": 1, "n_variants": 10})
        self.b = write_bundle(self.td, completes=False)
        registered(self.b, observed={"release_id": "OGS-00042", "completion_state": "observed_only",
                                     "n_analyses": 1, "n_variants": 10})
        fake_store(self.live(), "OGS-00042", "old")
        self.first = self.catalogue()
        self.b = write_bundle(self.td, completes=False, revision=2)
        write_records(self.b, self.artifacts, "build")
        fake_store(self.partial(), "OGS-00042-r2", "rebuilt")
        with interrupt_at("store-published"), self.assertRaises(Interrupted):
            self.register(self.b, force=True)
        self.record = (self.b.root / "validation.yaml").read_bytes()
        self.assertEqual((self.live() / "data.bin").read_text(), "rebuilt")
        self.assertTrue(self.backup().is_dir() and self.marker().is_file() and not self.partial().exists())
        # Meanwhile another Store publishes, and the catalogue is rebuilt for it.
        self.other_record = registered(self.other, observed={"release_id": "OGS-00043-r2", "n_analyses": 1,
                                                             "n_variants": 10})
        self.meanwhile = self.catalogue()

    def backup(self) -> Path:
        return paths.backup_store_path(STORE_ID, root=self.artifacts)

    def catalogue(self) -> tuple[str, dict[str, str]]:
        """Build the catalogue for the registry as it stands: its version, and each Store's pinned release."""
        catalog_root = self.td / "catalog-root"
        ensure_licence_tables(self.td / "stores")
        catalog_build.build_catalog(self.td / "stores", catalog_root, renderer=lambda _version: None)
        current = catalog_root / "catalog" / "current"
        connection = sqlite3.connect(current / "catalog.sqlite")
        try:
            rows = dict(connection.execute("SELECT store_id, release_id FROM stores").fetchall())
        finally:
            connection.close()
        return os.readlink(current), rows

    def versions(self) -> list[str]:
        return sorted(p.name for p in (self.td / "catalog-root" / "catalog" / "versions").iterdir())

    def test_meanwhile_the_old_pin_fails_clearly_and_the_other_store_is_served(self) -> None:
        self.assertEqual(self.meanwhile[1], {"OGS-00042": "OGS-00042", "OGS-00043": "OGS-00043-r2"})
        with self.assertRaisesRegex(ReleaseIdentityError, "publication .* is pending"):
            pinned_path(self.reload(self.b), self.meanwhile[1][STORE_ID], self.artifacts)

    def test_recovery_reverifies_the_live_store_and_publishes_it(self) -> None:
        register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)
        b = self.reload(self.b)
        self.assertEqual(b.validation["observed"]["release_id"], "OGS-00042-r2")
        self.assertFalse(self.marker().exists() or self.backup().exists())
        self.assertEqual((self.other.root / "validation.yaml").read_bytes(), self.other_record)
        version, rows = self.catalogue()
        self.assertEqual(rows, {"OGS-00042": "OGS-00042-r2", "OGS-00043": "OGS-00043-r2"})
        # The catalogue moves forward from the other Store's update; nothing is rewound or removed.
        self.assertNotIn(version, (self.first[0], self.meanwhile[0]))
        self.assertTrue({Path(self.first[0]).name, Path(self.meanwhile[0]).name} <= set(self.versions()))
        self.assertEqual(pinned_path(b, rows[STORE_ID], self.artifacts), self.live())
        old = pinned_path(b, self.first[1][STORE_ID], self.artifacts)
        self.assertEqual((old / "data.bin").read_text(), "old")

    def invocation(self) -> Any:
        return release.Invocation(config={"registry_root": str(self.td / "stores"),
                                          "artifact_root": str(self.artifacts)})

    def assert_left_pending(self) -> None:
        self.assertTrue(self.marker().is_file() and self.backup().is_dir())
        self.assertEqual((self.b.root / "validation.yaml").read_bytes(), self.record)
        self.assertEqual((self.other.root / "validation.yaml").read_bytes(), self.other_record)

    def test_neither_the_next_run_nor_a_failed_runs_settlement_recovers_a_correction(self) -> None:
        # ADR 0045, 17 Dec 2026: the operator stops, and recovers the affected Store by hand.
        locks = release.ReleaseLocks(self.artifacts)
        try:
            messages = release.recover_releases(self.invocation(), self.td / "stores", self.artifacts, locks)
        finally:
            locks.release_all()
        self.assertTrue(any(f"release {STORE_ID} --recover-publication" in m for m in messages), messages)
        self.assert_left_pending()
        snapshot = paths.force_snapshot_path(STORE_ID, "20261218T000000Z", root=self.artifacts)
        snapshot.mkdir()
        release.settle(self.invocation(), [(self.artifacts, STORE_ID)], [snapshot], succeeded=False)
        self.assert_left_pending()
        self.assertTrue(snapshot.is_dir())  # its records are the operator's to judge, with the marker

    def test_the_operator_recovers_the_one_store_explicitly(self) -> None:
        argv = ["--recover-publication", "--config", f"registry_root={self.td / 'stores'}",
                f"artifact_root={self.artifacts}"]
        self.assertEqual(release.main(["OGS-00043", *argv]), 1)  # nothing pending there; A is untouched
        self.assert_left_pending()
        for words in ([STORE_ID, "OGS-00043", *argv], [STORE_ID, "--dry-run", *argv]):
            with self.assertRaisesRegex(release.UsageError, "--recover-publication needs exactly one"):
                release.parse_invocation(words)
        self.assertEqual(release.main([STORE_ID, *argv]), 0)
        self.assertFalse(self.marker().exists() or self.backup().exists())
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2")
        self.assertEqual((self.other.root / "validation.yaml").read_bytes(), self.other_record)

    def test_explicit_recovery_still_refuses_changed_bytes(self) -> None:
        (self.live() / "data.bin").write_text("REBUILT")
        argv = [STORE_ID, "--recover-publication", "--config", f"registry_root={self.td / 'stores'}",
                f"artifact_root={self.artifacts}"]
        self.assertEqual(release.main(argv), 1)
        self.assert_left_pending()

    def test_the_corrected_rebuilds_marker_binds_its_exact_bytes(self) -> None:
        marker = json.loads(self.marker().read_text())
        self.assertEqual(marker["identity"]["content_digest"], sha("rebuilt"))

    def test_a_live_store_substituted_after_the_rename_is_not_recorded(self) -> None:
        # The last is the same size: only the digest of every byte sees it.
        for reports, content in (("OGS-00042", "rebuilt"), ("OGS-00042-r2", "substituted, longer"),
                                 ("OGS-00042-r2", "REBUILT")):
            with self.subTest(reports=reports, content=content):
                self.setUp()
                fake_store(self.live(), reports, content)
                with self.assertRaisesRegex(register.PublicationError, "not the Store the marker verified"):
                    register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)
                self.assertEqual((self.b.root / "validation.yaml").read_bytes(), self.record)
                self.assertEqual((self.backup() / "data.bin").read_text(), "old")
                self.assertTrue(self.marker().is_file())
                self.assertFalse(paths.record_path(STORE_ID, "register", root=self.artifacts).exists())
                self.assertEqual(self.catalogue()[1], self.meanwhile[1])
                # While the marker stands, the old pin reads nothing, whatever the substitute says it is.
                with self.assertRaisesRegex(ReleaseIdentityError, "publication .* is pending"):
                    pinned_path(self.reload(self.b), "OGS-00042", self.artifacts)


class TestASealedCorrectionsMarker(Fixture):
    """A same-ID correction's marker: sealed, with the `work/` files it refreshes (#619).

    `publish_correction` writes it, and its own run finishes it with the seal
    in place of a second digest; an operator's recovery reads the digest again.
    Either way the marker passes `load_publication_marker`, the Store's files
    get their write bit back, and the corrected `work/` files replace the old
    ones, which the archive keeps.
    """

    def setUp(self) -> None:
        super().setUp()
        self.serving(live="OGS-00042", record=served_record("OGS-00042"))
        self.b = write_bundle(self.td, completes=False, revision=2)
        registered(self.b, status="candidate", observed={"release_id": "OGS-00042"})
        write_records(self.b, self.artifacts, "build")
        fake_store(self.live(), "OGS-00042", "replaced")
        fake_store(self.partial(), "OGS-00042-r2", "rebuilt")
        self.work = paths.work_dir(STORE_ID, root=self.artifacts)
        self.work.mkdir(parents=True, exist_ok=True)
        self.staged_work = self.work / "correction-20261225T000000Z"
        self.staged_work.mkdir()
        self.files = {}
        for name, old, new in (("analyses.tsv", "old\n", "new\n"),
                               ("analyses.exclusions.json", "{}\n", '{"dropped": []}\n')):
            (self.work / name).write_text(old)
            (self.staged_work / name).write_text(new)
            self.files[name] = {"before": hashlib.sha256(old.encode()).hexdigest(),
                                "after": hashlib.sha256(new.encode()).hexdigest()}

    def interrupt_as_a_correction(self, boundary: str) -> release_identity.Seal:
        with interrupt_at(boundary), self.assertRaises(Interrupted):
            self.register(self.b, force=True)
        seal = release_identity.seal(self.partial() if self.partial().exists() else self.live())
        marker = json.loads(self.marker().read_text())
        marker["identity"][release_identity.CORRECTION] = True
        marker[release_identity.SEALED] = seal.marker_spec()
        marker[register.CORRECTION_WORK] = {"staged": str(self.staged_work), "files": self.files}
        self.marker().write_text(json.dumps(marker))
        return seal

    def assert_published(self) -> None:
        self.assertFalse(self.marker().exists() or self.partial().exists())
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2")
        self.assertTrue((self.live() / "data.bin").stat().st_mode & 0o200, "write bit given back")
        self.assertEqual((self.work / "analyses.tsv").read_text(), "new\n")
        self.assertFalse(self.staged_work.exists())
        archived = list(paths.replaced_dir(STORE_ID, "x", root=self.artifacts).parent.glob("*/work/analyses.tsv"))
        self.assertEqual([a.read_text() for a in archived], ["old\n"])

    def test_its_own_run_finishes_it_with_the_seal_and_no_second_digest(self) -> None:
        seal = self.interrupt_as_a_correction("marker-written")
        with patch.object(Engine, "content_digest", False):  # a digest call would now report none
            register.complete_publication(STORE_ID, self.artifacts, staged_registry=self.td / "stores",
                                          by=register.BY_OWN_RUN, sealed=seal)
        self.assert_published()

    def test_a_write_after_the_seal_keeps_the_marker(self) -> None:
        seal = self.interrupt_as_a_correction("marker-written")
        data = self.partial() / "data.bin"
        data.chmod(0o644)
        data.write_text("REBUILT")  # same size
        with self.assertRaisesRegex(register.PublicationError, "changed after it was sealed"):
            register.complete_publication(STORE_ID, self.artifacts, staged_registry=self.td / "stores",
                                          by=register.BY_OWN_RUN, sealed=seal)
        self.assertTrue(self.marker().is_file() and self.partial().is_dir())
        self.assertEqual((self.work / "analyses.tsv").read_text(), "old\n")

    def test_the_operator_recovers_it_from_either_side_of_the_rename(self) -> None:
        for boundary in ("marker-written", "store-published"):
            with self.subTest(boundary=boundary):
                self.setUp()
                self.interrupt_as_a_correction(boundary)
                invocation = release.Invocation(stage=True, config={
                    "registry_root": str(self.td / "stores"), "artifact_root": str(self.artifacts)})
                self.assertEqual(release.recover_publication(invocation, STORE_ID, self.artifacts),
                                 f"release: completed the interrupted publication of {STORE_ID}")
                self.assert_published()

    def assert_nothing_moved(self) -> None:
        self.assertTrue(self.marker().is_file(), "the marker is kept for an operator")
        self.assertTrue(self.partial().is_dir(), "the candidate is still staged")
        self.assertEqual((self.live() / "data.bin").read_text(), "replaced", "the published Store is still the old one")
        self.assertEqual(list(paths.replaced_dir(STORE_ID, "x", root=self.artifacts).parent.glob("*")), [],
                         "nothing archived")

    def test_a_replay_whose_staged_work_files_are_gone_refuses_before_moving_either_store(self) -> None:
        # A host crash can keep the marker and lose the staging directory's entry (#619 review 2).
        self.interrupt_as_a_correction("marker-written")
        shutil.rmtree(self.staged_work)
        with self.assertRaisesRegex(register.PublicationError, r"staged replacement .* is missing"):
            register.complete_publication(STORE_ID, self.artifacts, staged_registry=self.td / "stores",
                                          by=register.BY_OPERATOR)
        self.assert_nothing_moved()
        self.assertEqual((self.work / "analyses.tsv").read_text(), "old\n")

    def test_a_replay_whose_live_work_file_is_neither_refuses_before_moving_either_store(self) -> None:
        self.interrupt_as_a_correction("marker-written")
        (self.work / "analyses.exclusions.json").write_text("someone else's\n")
        with self.assertRaisesRegex(register.PublicationError, "neither the file the correction replaces"):
            register.complete_publication(STORE_ID, self.artifacts, staged_registry=self.td / "stores",
                                          by=register.BY_OPERATOR)
        self.assert_nothing_moved()
        self.assertEqual((self.work / "analyses.tsv").read_text(), "old\n", "neither work file was written")

    def test_a_replay_after_the_seal_gives_back_only_the_write_bits_it_took(self) -> None:
        # A file that was read-only before the seal stays read-only after publication (#619 review 2).
        kept = self.partial() / "kept-read-only"
        kept.write_text("x")
        kept.chmod(0o440)
        self.interrupt_as_a_correction("marker-written")
        register.complete_publication(STORE_ID, self.artifacts, staged_registry=self.td / "stores",
                                      by=register.BY_OPERATOR)
        self.assert_published()
        self.assertEqual((self.live() / "kept-read-only").stat().st_mode & 0o777, 0o440)

    def modes(self, tree: Path) -> dict[str, int]:
        return {str(f.relative_to(tree)): f.lstat().st_mode for f in sorted(tree.rglob("*"))}

    def test_the_live_store_passed_as_staged_is_refused_with_every_mode_unchanged(self) -> None:
        from ogstores import publish_correction
        shutil.rmtree(self.partial())
        (self.live() / "data.bin").chmod(0o440)
        (self.live() / "other").write_text("y")
        (self.live() / "other").chmod(0o444)
        before = self.modes(self.live())
        with self.assertRaises(publish_correction.CorrectionPublicationRefused):
            publish_correction.publish_correction(
                STORE_ID, self.live(), self.td / "acceptance.yaml", registry_root=self.td / "stores",
                artifact_root=self.artifacts)
        self.assertEqual(self.modes(self.live()), before)

    def test_a_refusal_after_the_seal_gives_back_only_the_write_bits_it_took(self) -> None:
        from ogstores import correction_review, publish_correction
        shutil.rmtree(self.partial())
        staged = self.live().parent / "store.opengwasdb.correction"
        fake_store(staged, "OGS-00042-r2", "rebuilt")
        (staged / "kept").write_text("k")
        (staged / "kept").chmod(0o440)
        before = self.modes(staged)
        acceptance = type("A", (), {"store_id": STORE_ID, "proof": ()})()
        with patch.object(correction_review, "load_acceptance", return_value=acceptance), \
                patch.object(correction_review, "review",
                             side_effect=correction_review.CorrectionReviewRefused("the review refuses")), \
                self.assertRaisesRegex(publish_correction.CorrectionPublicationRefused, "the review refuses"):
            publish_correction.publish_correction(
                STORE_ID, staged, self.td / "acceptance.yaml", registry_root=self.td / "stores",
                artifact_root=self.artifacts)
        self.assertEqual(self.modes(staged), before)

    def test_a_marker_naming_work_files_outside_the_stores_work_is_refused(self) -> None:
        self.interrupt_as_a_correction("marker-written")
        marker = json.loads(self.marker().read_text())
        marker[register.CORRECTION_WORK]["staged"] = str(self.td / "elsewhere")
        self.marker().write_text(json.dumps(marker))
        with self.assertRaisesRegex(register.PublicationError, "not a publication marker"):
            register.load_publication_marker(STORE_ID, self.artifacts)
        marker[register.CORRECTION_WORK]["staged"] = str(self.staged_work)
        marker["archive"] = None
        self.marker().write_text(json.dumps(marker))
        with self.assertRaisesRegex(register.PublicationError, "not a publication marker"):
            register.load_publication_marker(STORE_ID, self.artifacts)


class TestAStagedCorrectionWaitsForItsOperator(Fixture):
    """A staged corrected rebuild interrupted mid-publication is finished only by its Store's explicit recovery.

    Every route that meets a pending marker on its way, an Increment's
    publication included, goes through one admission
    (`register.complete_publication`'s `by`): a correction's marker is left,
    with nothing changed, for `release <ID> --recover-publication`. That
    recovery reads the serving deployment's history again before it renames
    or records anything, and its own Store, already renamed into place, is
    not mistaken for a claim (ADR 0045, amendment of 17 Dec 2026).
    """

    def setUp(self) -> None:
        super().setUp()
        self.serving_root = self.serving(live="OGS-00042", record=served_record("OGS-00042"))
        self.other = write_bundle(self.td, completes=False, store_id="OGS-00043")
        self.other_record = registered(self.other, observed={"release_id": "OGS-00043"})
        self.b = write_bundle(self.td, completes=False, revision=2)
        # The staged registry holds a copy of serving's record, as a candidate.
        self.record = registered(self.b, status="candidate", observed={"release_id": "OGS-00042"})
        write_records(self.b, self.artifacts, "build")
        fake_store(self.partial(), "OGS-00042-r2", "rebuilt")

    def interrupt(self, boundary: str) -> None:
        with interrupt_at(boundary), self.assertRaises(Interrupted):
            self.register(self.b)
        self.assertTrue(self.marker().is_file())

    def invocation(self) -> Any:
        return release.Invocation(stage=True, config={"registry_root": str(self.td / "stores"),
                                                      "artifact_root": str(self.artifacts)})

    def assert_left_pending(self, *, staged: bool) -> None:
        self.assertTrue(self.marker().is_file())
        self.assertEqual(self.partial().is_dir(), staged)
        self.assertEqual(self.live().is_dir(), not staged)
        self.assertEqual((self.b.root / "validation.yaml").read_bytes(), self.record)
        self.assertFalse(paths.record_path(STORE_ID, "register", root=self.artifacts).exists())
        self.assertEqual((self.other.root / "validation.yaml").read_bytes(), self.other_record)

    def test_publishing_an_increment_leaves_it_for_the_operator(self) -> None:
        from ogstores import publish_increment

        self.interrupt("store-published")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = publish_increment.main([STORE_ID, "--artifact-root", str(self.artifacts),
                                           "--registry-root", str(self.td / "stores")])
        self.assertEqual(code, 1)
        self.assertIn(f"release {STORE_ID} --recover-publication", stderr.getvalue())
        self.assert_left_pending(staged=False)

    def test_no_route_on_its_way_finishes_it(self) -> None:
        self.interrupt("store-published")
        registry = self.td / "stores"
        routes = {
            "complete_publication": lambda: register.complete_publication(
                STORE_ID, self.artifacts, staged_registry=registry),
            "finish_publication": lambda: release.finish_publication(self.invocation(), STORE_ID, self.artifacts),
            "finish_build_phase_publication": lambda: register.finish_build_phase_publication(
                STORE_ID, self.artifacts, staged_registry=registry),
        }
        for name, route in routes.items():
            with self.subTest(route=name):
                with self.assertRaisesRegex(register.PublicationError,
                                            f"corrected rebuild.*release {STORE_ID} --recover-publication"):
                    route()
                self.assert_left_pending(staged=False)

    def test_the_operator_finishes_it_whether_or_not_it_was_renamed(self) -> None:
        for boundary in ("marker-written", "store-published"):
            with self.subTest(boundary=boundary):
                self.setUp()
                self.interrupt(boundary)
                self.assertEqual(release.recover_publication(self.invocation(), STORE_ID, self.artifacts),
                                 f"release: completed the interrupted publication of {STORE_ID}")
                self.assertFalse(self.marker().exists() or self.partial().exists())
                self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2")
                self.assertEqual((self.other.root / "validation.yaml").read_bytes(), self.other_record)

    def test_an_id_serving_claimed_meanwhile_stops_the_recovery(self) -> None:
        for boundary in ("marker-written", "store-published"):
            with self.subTest(boundary=boundary):
                self.setUp()
                self.interrupt(boundary)
                # Meanwhile the serving deployment registers other bytes as OGS-00042-r2.
                fake_store(paths.store_path(STORE_ID, root=self.serving_root / "artifacts"), "OGS-00042-r2", "theirs")
                (self.serving_root / "stores" / STORE_ID / "validation.yaml").write_text(
                    yaml.safe_dump(served_record("OGS-00042-r2")))
                with self.assertRaisesRegex(register.PublicationError,
                                            "as release OGS-00042-r2: .*already served.*serving"):
                    release.recover_publication(self.invocation(), STORE_ID, self.artifacts)
                self.assert_left_pending(staged=boundary == "marker-written")

    def test_a_build_phase_correction_is_finished_by_its_own_run_only(self) -> None:
        # Under the entry point the build phase's register job leaves its marker for the run to remove;
        # the completion's first step finishes it, as the run's own, and nothing else does.
        before = run.utc_stamp(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5))
        self.register(self.b, finalize=False)
        later = run.utc_stamp(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5))
        registry = self.td / "stores"
        for release_run in (None, later):
            with self.subTest(release_run=release_run):
                with self.assertRaisesRegex(register.PublicationError, "--recover-publication"):
                    register.finish_build_phase_publication(STORE_ID, self.artifacts, staged_registry=registry,
                                                            release_run=release_run)
                self.assertTrue(self.marker().is_file())
        self.assertTrue(register.finish_build_phase_publication(STORE_ID, self.artifacts, staged_registry=registry,
                                                                release_run=before))
        self.assertFalse(self.marker().exists())

    def test_an_ordinary_marker_is_still_finished_on_the_way(self) -> None:
        # A first publication: serving has published nothing for this Store yet.
        shutil.rmtree(paths.store_path(STORE_ID, root=self.serving_root / "artifacts"))
        (self.serving_root / "stores" / STORE_ID / "validation.yaml").unlink()
        self.b = write_bundle(self.td, completes=False, revision=None)
        (self.b.root / "validation.yaml").unlink()
        write_records(self.b, self.artifacts, "build")
        shutil.rmtree(self.partial())
        fake_store(self.partial(), "OGS-00042", "first")
        self.interrupt("store-published")
        self.assertTrue(release.finish_publication(self.invocation(), STORE_ID, self.artifacts))
        self.assertFalse(self.marker().exists())
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042")


# -- a synthetic engine that runs the completion sequence --------------------------------

#: The engine's contract for `info --content-digest` (opengwasdb #579, paired with #627).
CONTRACT_ALGORITHM = "opengwasdb-store-content-sha256-v1"
RULE = "opengwasdb.completion.reference-n.largest-stored-n"
#: The review receipt: which exact engine commit was reviewed as applying which rule.
#: The engine commit is read from it here, never written: a receipt in `docs/data/` is a
#: record of what was checked, and `pixi.lock` stays the one place the pin is written (#253).
RECEIPT = Path(__file__).resolve().parents[2] / "docs" / "data" / "reviewed-producers.json"
REVIEWED_RULE_ENGINE = json.loads(RECEIPT.read_text(encoding="utf-8"))["reviews"][0]["engine_commit"]
#: Engines that are not reviewed producers of the rule: #587's first merge, the pin before
#: #627 (both predate the rule or the digest), #579's merge carrying the rule without the
#: digest, and a commit a future lock could name.
UNREVIEWED = {
    "45ea0397": "45ea0397bbd368a30028227814b4e93f19693c8b",
    "6d105a51": "6d105a515c9cbd59cc9a167eb2f8af02df205dbd",
    "2c068160": "2c068160ee57aa6d4e0541b4c210b498202124e1",
    "a future lock": "e" * 40,
}

FAKE_ENGINE = """\
import hashlib, json, os, sys
from pathlib import Path

command, args = (sys.argv[1] if len(sys.argv) > 1 else "--help"), sys.argv[2:]
if command in ("--help", "-h") or "--help" in args:
    print("Commands: info complete-hybrid complete-hybrid-resume build-dense-rho clump regenerate-overview validate "
          "check-observed-view")
    sys.exit(0)
def append(path, text):
    with open(Path(path) / "data.bin", "a", encoding="utf-8") as handle:
        handle.write(text)
if command == "info":  # as `info_stub` answers
    store = Path(args[0])
    try:
        payload = json.loads((store / "info.json").read_text())
        data = (store / "data.bin").read_bytes()
    except FileNotFoundError:
        sys.exit(f"error: {store}: not a Store")
    if "--fingerprint" in args:
        payload["fingerprint"] = {"algorithm": "fixture-v1", "sha256": hashlib.sha256(
            f"{len(data)}:{json.dumps(payload, sort_keys=True)}".encode()).hexdigest()}
    if "--content-digest" in args:
        payload["content_digest"] = {"algorithm": "%s", "sha256": hashlib.sha256(data).hexdigest()}
    print(json.dumps(payload))
elif command in ("complete-hybrid", "complete-hybrid-resume"):
    # As a 0.4.0 writer: a checkpoint beside the destination, which a fresh start refuses
    # and `complete-hybrid-resume` takes every parameter from; removed once it is done.
    if command == "complete-hybrid":
        parent, dest = Path(args[0]), Path(args[1])
        release = args[args.index("--release-id") + 1]
        checkpoint = dest.parent / f".{dest.name}.checkpoint"
        if dest.exists() and "--overwrite" not in args:  # as the engine's `require_fresh_destination`
            sys.exit(f"error: Destination already exists: {dest}. Use overwrite=True.")
        if checkpoint.exists() and "--overwrite" not in args:
            sys.exit(f"error: {checkpoint} exists; resume it with complete-hybrid-resume {checkpoint}")
        checkpoint.mkdir(parents=True, exist_ok=True)
        (checkpoint / "build_params.json").write_text(json.dumps(
            {"source": str(parent), "dest": str(dest), "release": release}))
        # As the engine attests the panel it read, and keeps each finished block, in the checkpoint.
        (checkpoint / "panel-read-version").write_text("1")
        (checkpoint / "blocks").mkdir()
        (checkpoint / "blocks" / "0.done").write_text("block 0")
    else:
        checkpoint = Path(args[0])
        params = json.loads((checkpoint / "build_params.json").read_text())
        parent, dest, release = Path(params["source"]), Path(params["dest"]), params["release"]
        if dest.exists():  # as the engine's staging guard
            sys.exit(f"error: Destination already exists: {dest}. Use overwrite=True.")
        if not (checkpoint / "panel-read-version").is_file():  # as the engine's checkpoint check
            sys.exit(f"error: {checkpoint} has no panel attestation; it cannot be resumed")
    if os.environ.get("FAKE_INTERRUPT") == command:  # the work is staged beside, not at, its destination
        staging = dest.parent / f".{dest.name}.staging"
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "data.bin").write_text("half")
        sys.exit("fake engine: interrupted")
    source = json.loads((parent / "info.json").read_text())
    built = (parent / "data.bin").read_text()
    if os.environ.get("FAKE_REPLACE_PANEL") == command:  # the panel is replaced after the start read it
        panel = Path(args[args.index("--ld-panel") + 1])
        (panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
        built += "|panel-v2"
    for where, store_id in ((dest, source["store_id"]), (dest / "dense", source["store_id"] + "-dense")):
        where.mkdir(parents=True, exist_ok=True)
        (where / "info.json").write_text(json.dumps({
            "store_id": store_id, "release_id": release,
            "provenance": {"source_release_id": source["release_id"]}}))
        (where / "data.bin").write_text(built + "|completed")
    if os.environ.get("FAKE_TOUCH_INPUT"):
        (parent / "data.bin").write_text(built.upper())
    # Stopped after the destination is committed, as the engine commits it before removing its checkpoint.
    if os.environ.get("FAKE_STOP_BEFORE_CLEANUP") == command:
        sys.exit("fake engine: stopped before its checkpoint was removed")
    if os.environ.get("FAKE_STOP_MID_CLEANUP") == command:
        (checkpoint / "build_params.json").unlink()
        sys.exit("fake engine: stopped while its checkpoint was being removed")
    # Stopped while its recursive removal had reached the attestation, not yet the parameters or blocks.
    if os.environ.get("FAKE_STOP_PARTWAY_CLEANUP") == command:
        (checkpoint / "panel-read-version").unlink()
        sys.exit("fake engine: stopped partway through removing its checkpoint")
    import shutil
    shutil.rmtree(checkpoint)
    print(json.dumps({"n_variants": 10, "n_analyses": 1, "format_version": "0.4.0"}))
elif command == "clump":
    ld_store = Path(args[args.index("--ld-store") + 1].split("=", 1)[1])
    if os.environ.get("FAKE_TOUCH_INPUT"):
        (ld_store / "ld.bin").write_text("LD")
    if os.environ.get("FAKE_INTERRUPT") == command:  # killed part-way through writing the Store in place
        append(args[0], "|clu")
        sys.exit("fake engine: interrupted")
    append(args[0], "|clump")
elif command == "build-dense-rho":  # writes the Store in place, as Rho does
    append(args[0], "|rho")
elif command == "regenerate-overview":
    append(args[0], "|overview")
elif command == "validate":
    print(json.dumps({"errors": [], "ok": True, "warnings": []}))
elif command == "check-observed-view":
    verdict = json.dumps({"seed": 20261021, "totals": {}, "failures": [], "passed": True})
    output = Path(args[args.index("--output") + 1])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(verdict)
    print(verdict)
else:
    sys.exit(f"fake engine: no command {command}")
sys.exit(1 if os.environ.get("FAKE_FAIL") == command else 0)
""" % CONTRACT_ALGORITHM


def sha(text: str) -> dict[str, str]:
    return {"algorithm": CONTRACT_ALGORITHM, "sha256": hashlib.sha256(text.encode()).hexdigest()}


def tree_digest(files: dict[str, bytes]) -> dict[str, str]:
    """A non-Store input directory's digest as `release_identity.content_digest` documents its framing."""
    members = sorted([name, hashlib.sha256(data).hexdigest()] for name, data in files.items())
    return {"algorithm": "ogstores-content-sha256-v1",
            "sha256": hashlib.sha256(json.dumps(members).encode()).hexdigest()}


def write_tree(root: Path, files: dict[str, bytes]) -> Path:
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    return root


#: The fixture LD panel (`--ld-panel`, a root of `<ancestry>/<chr>/...`) and LD Store.
PANEL = {"EUR/1/block.bin": b"panel-v1"}
LD_STORE = {"ld.bin": b"ld"}


class CompletionSequence(Fixture):
    """A Hybrid completing its own Store, run step by step by `run.execute_step` under a fake engine.

    Its build phase is published and registered; the completion phase is
    the workflow's, with `release_identity.bind_evidence` applied as the
    workflow applies it.
    """

    #: Whether the recipe also clumps against an LD Store (a post step's own input).
    CLUMPS = False
    #: Whether it also builds Rho first, in place, as OGS-00011 does (Rho, then Clumps).
    RHO = False

    def setUp(self) -> None:
        super().setUp()
        Engine.content_digest = True
        self.panel = write_tree(self.td / "ld-panel", PANEL)
        self.ld_store = write_tree(self.td / "ld" / "EUR.store", LD_STORE)
        self.b = write_bundle(
            self.td, completes=True, layout="hybrid", revision=2,
            build_options={"source-assembly": "hg38", "variant-reference": "/data/v.txt.gz"},
            complete_options={"ld-panel": str(self.panel), "ancestry": "EUR", "max-components": 200},
            post={**({"rho": True} if self.RHO else {}), "clumps": True, "ld_stores": {"EUR": str(self.ld_store)}}
            if self.CLUMPS else None)
        self.source = fake_store(self.live(), "OGS-00042-r2", "built", dense="OGS-00042-r2")
        registered(self.b, observed={"release_id": "OGS-00042-r2", "completion_state": "observed_only"})
        write_records(self.b, self.artifacts, "build")
        write_register(self.artifacts, "register", [
            paths.record_path(STORE_ID, s.name, root=self.artifacts)
            for s in plan(self.b, artifact_root=self.artifacts) if s.phase == "build"])
        bin_dir = self.td / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "opengwasdb"
        fake.write_text(f"#!{sys.executable}\n{FAKE_ENGINE}", encoding="utf-8")
        fake.chmod(0o755)
        self.env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
        self.engine_commit = REVIEWED_RULE_ENGINE
        for patcher in (
            patch.object(run, "get_opengwasdb_revision", side_effect=lambda **_: self.engine_commit),
            patch.object(engine, "executable_commit", side_effect=lambda *_: self.engine_commit),
            patch.object(run, "get_opengwasdb_version", return_value="0.35.0"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def steps(self) -> list[Any]:
        bound = release_identity.bind_evidence(plan(self.b, artifact_root=self.artifacts))
        return [step for step in bound if step.phase == "completion"]

    def execute(self, name: str, *, resume: bool = False, **env: str) -> Any:
        step = next(s for s in self.steps() if s.name == name)
        return run.execute_step(step, bundle=self.reload(self.b), artifact_root=self.artifacts,
                                env={**self.env, **env}, check=False, resume=resume)

    def run_completion(self, *, after_complete: Any = None) -> None:
        for step in self.steps():
            self.execute(step.name)
            if step.name == "complete" and after_complete is not None:
                after_complete()

    def record(self, name: str) -> dict[str, Any]:
        return run.read_record(paths.record_path(STORE_ID, name, root=self.artifacts))

    def rewrite(self, name: str, change: Any) -> None:
        record = self.record(name)
        change(record)
        run.write_record_atomically(record, paths.record_path(STORE_ID, name, root=self.artifacts))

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


class TestTheReviewedProducer(unittest.TestCase):
    """One place names the engine reviewed for the ruled rule, and only the Hybrid completion is bound to it."""

    def test_the_receipt_names_one_reviewed_engine_and_it_is_the_locked_one(self) -> None:
        self.assertEqual(release_identity.INTENDED_RULES, {"complete-hybrid": RULE})
        self.assertEqual(release_identity.REVIEW_RECEIPT, RECEIPT)
        reviewed = frozenset(r["engine_commit"] for r in json.loads(RECEIPT.read_text(encoding="utf-8"))["reviews"])
        self.assertIn(REVIEWED_RULE_ENGINE, reviewed)
        self.assertEqual(release_identity.reviewed_producers(), {RULE: reviewed})
        # Today's lock names the reviewed engine. A pin move to an unreviewed engine fails
        # here and refuses every Hybrid completion, until its own review is recorded.
        self.assertEqual(engine.locked_commit(RECEIPT.parents[2] / "pixi.lock"), REVIEWED_RULE_ENGINE)
        release_identity.require_reviewed_producer(RULE, REVIEWED_RULE_ENGINE, use="test")

    def test_the_receipt_is_self_contained(self) -> None:
        """Each review says what was reviewed and where it can be read, publicly; no local run directory."""
        for review in json.loads(RECEIPT.read_text(encoding="utf-8"))["reviews"]:
            self.assertIn(review["engine_commit"], review["reviewed"])
            self.assertTrue(any("https://github.com/opengwas/" in item for item in review["evidence"]))
            self.assertNotIn("/data/", json.dumps(review))
            self.assertTrue(review["confirmed"]["where"].startswith("https://github.com/opengwas/"),
                            "each review names the public record of the owner's confirmation")
            self.assertNotIn("awaiting", json.dumps(review).lower())

    def test_an_unreviewed_engine_is_refused_whatever_the_lock_names(self) -> None:
        for name, commit in {**UNREVIEWED, "abbreviated": REVIEWED_RULE_ENGINE[:12],
                             "upper case": REVIEWED_RULE_ENGINE.upper(), "unavailable": "unavailable"}.items():
            with self.subTest(engine=name), patch.object(engine, "locked_commit", return_value=commit):
                with self.assertRaisesRegex(ReleaseIdentityError, "not an engine reviewed"):
                    release_identity.require_reviewed_producer(RULE, commit, use="test")
        with self.assertRaisesRegex(ReleaseIdentityError, "not an engine reviewed"):
            release_identity.require_reviewed_producer("another.rule", REVIEWED_RULE_ENGINE, use="test")

    def test_the_receipt_fails_closed(self) -> None:
        good = json.loads(RECEIPT.read_text(encoding="utf-8"))
        review = good["reviews"][0]
        broken = {
            "absent": None,
            "not JSON": "{",
            "not an object": [],
            "another schema": {**good, "schema": "ogstores-reviewed-producers-v0"},
            "an extra key": {**good, "note": "x"},
            "no reviews": {**good, "reviews": []},
            "a review not an object": {**good, "reviews": ["x"]},
            "a review missing a key": {**good, "reviews": [{k: v for k, v in review.items() if k != "reviewed"}]},
            "a review with an extra key": {**good, "reviews": [{**review, "trusted": True}]},
            "an abbreviated commit": {**good, "reviews": [{**review, "engine_commit": review["engine_commit"][:12]}]},
            "an empty rule": {**good, "reviews": [{**review, "rule": ""}]},
            "no evidence": {**good, "reviews": [{**review, "evidence": []}]},
            "evidence not a list": {**good, "reviews": [{**review, "evidence": review["evidence"][0]}]},
            "an empty item of evidence": {**good, "reviews": [{**review, "evidence": [*review["evidence"], " "]}]},
            "an empty statement": {**good, "reviews": [{**review, "reviewed": " "}]},
            "a review not confirmed": {**good, "reviews": [{k: v for k, v in review.items() if k != "confirmed"}]},
            "a confirmation with no record": {**good, "reviews": [{**review, "confirmed": {
                **review.get("confirmed", {}), "where": ""}}]},
            "a confirmation not public": {**good, "reviews": [{**review, "confirmed": {
                **review.get("confirmed", {}), "where": "/data/opengwasdb/work/notes.md"}}]},
            "a draft beside confirmed reviews": {**good, "reviews": [
                {k: v for k, v in review.items() if k != "confirmed"}, *good["reviews"][1:]]},
        }
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            for name, document in broken.items():
                receipt = Path(td) / f"{len(name)}.json"
                if document is not None:
                    receipt.write_text(document if isinstance(document, str) else json.dumps(document))
                with self.subTest(receipt=name), patch.object(release_identity, "REVIEW_RECEIPT", receipt):
                    with self.assertRaisesRegex(ReleaseIdentityError, "review receipt"):
                        release_identity.require_reviewed_producer(RULE, REVIEWED_RULE_ENGINE, use="test")
            other_rule = Path(td) / "other-rule.json"
            other_rule.write_text(json.dumps({**good, "reviews": [{**review, "rule": "another.rule"}]}))
            with patch.object(release_identity, "REVIEW_RECEIPT", other_rule):
                with self.assertRaisesRegex(ReleaseIdentityError, "not an engine reviewed"):
                    release_identity.require_reviewed_producer(RULE, REVIEWED_RULE_ENGINE, use="test")

    def test_the_bound_sequence_is_the_hybrid_completion_and_the_steps_after_it(self) -> None:
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            hybrid = write_bundle(Path(td), completes=True, layout="hybrid")
            bound = release_identity.bind_evidence(plan(hybrid, artifact_root=Path(td) / "artifacts"))
            self.assertEqual([(s.phase, s.name) for s in bound if s.evidence_rule == RULE], [
                ("completion", "complete"), ("completion", "completion-overview"),
                ("completion", "completion-validate"), ("completion", OBSERVED_VIEW_CHECK_STEP)])
            self.assertTrue(all(s.evidence_rule is None for s in bound if s.phase == "build"))
            self.assertTrue(all(s.evidence_rule is None for s in plan(hybrid, artifact_root=Path(td))))
            for other in (write_bundle(Path(td), completes=True, store_id="OGS-00043"),
                          write_bundle(Path(td), completes=False, layout="hybrid", store_id="OGS-00044")):
                with self.subTest(store=other.store_id):
                    bound = release_identity.bind_evidence(plan(other, artifact_root=Path(td) / "artifacts"))
                    self.assertTrue(all(s.evidence_rule is None for s in bound))


class TestACompatibleCompletionIsAccepted(CompletionSequence):
    """The reviewed engine's completion, its steps and a retry are accepted on their recorded evidence."""

    def test_the_step_records_its_receipt_and_each_later_step_its_content(self) -> None:
        self.run_completion()
        evidence = self.record("complete")["evidence"]
        self.assertEqual(evidence["rule"], RULE)
        self.assertEqual(evidence["engine_commit"], REVIEWED_RULE_ENGINE)
        self.assertEqual(evidence["planned_argv"], self.record("complete")["planned_argv"])
        self.assertEqual(evidence["argv"], self.record("complete")["argv"])
        self.assertEqual(evidence["inputs"], [{"path": str(self.live()), "digest": sha("built")},
                                              {"path": str(self.panel), "digest": tree_digest(PANEL)}])
        self.assertEqual(evidence["output"], sha("built|completed"))
        self.assertEqual(self.record("completion-overview")["evidence"], {
            "received": sha("built|completed"), "resulting": sha("built|completed|overview"), "inputs": []})
        self.assertEqual(self.record("completion-validate")["evidence"], {
            "received": sha("built|completed|overview"), "resulting": sha("built|completed|overview"), "inputs": []})

    def test_it_publishes_under_its_fresh_identity_and_binds_the_marker_to_its_bytes(self) -> None:
        self.run_completion()
        with patch.object(register, "complete_publication", return_value=None):
            record = self.register_completion()
        self.assertEqual(record["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual(json.loads(self.marker().read_text())["identity"]["content_digest"],
                         sha("built|completed|overview"))
        register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)
        self.assertEqual((self.live() / "data.bin").read_text(), "built|completed|overview")

    def test_a_newer_validator_does_not_matter(self) -> None:
        self.execute("complete")
        self.engine_commit = NEWER
        for step in self.steps()[1:]:
            self.execute(step.name)
        self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_an_interrupted_completion_is_retried(self) -> None:
        self.assertFalse(self.execute("complete", FAKE_FAIL="complete-hybrid").success)
        self.assertNotIn("evidence", self.record("complete"))
        run.prepare_release_run([(self.artifacts, STORE_ID)], completing={STORE_ID}, registry_root=self.td / "stores")
        self.run_completion()
        self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")


class TestAnInterruptedHybridCompletionResumes(CompletionSequence):
    """An interrupted 0.4.0 Hybrid completion resumes from its checkpoint, only as it was started (#627).

    The engine refuses a fresh `complete-hybrid` while the checkpoint
    beside its destination stands, so a compatible retry is
    `complete-hybrid-resume`: by the reviewed engine that started it, from
    the plan, and so the release identity, it started from, on the input
    content it started from. Anything else refuses and keeps the checkpoint;
    no refusal offers `force`.
    """

    def interrupt(self) -> None:
        self.assertFalse(self.execute("complete", FAKE_INTERRUPT="complete-hybrid").success)
        self.assertTrue(self.checkpoint().is_dir())
        self.assertTrue(paths.completion_start_path(STORE_ID, root=self.artifacts).is_file())
        # The next, unforced run keeps both (`prepare_release_run`).
        run.prepare_release_run([(self.artifacts, STORE_ID)], completing={STORE_ID},
                                registry_root=self.td / "stores")
        self.assertTrue(self.checkpoint().is_dir())

    def checkpoint(self) -> Path:
        return paths.completion_checkpoint_path(STORE_ID, root=self.artifacts)

    def assert_not_resumed(self, pattern: str, **env: str) -> None:
        with self.assertRaisesRegex((run.ResumeRefusedError, ReleaseIdentityError), pattern) as refused:
            self.execute("complete", **env)
        self.assertNotIn("force", str(refused.exception))
        self.assertTrue(self.checkpoint().is_dir())
        self.assertTrue(paths.completion_start_path(STORE_ID, root=self.artifacts).is_file())

    def test_a_compatible_checkpoint_resumes_and_publishes(self) -> None:
        self.interrupt()
        self.run_completion()
        complete = self.record("complete")
        self.assertEqual(complete["argv"][1:3], ["complete-hybrid-resume", str(self.checkpoint())])
        self.assertEqual(complete["planned_argv"][1], "complete-hybrid")
        self.assertEqual(complete["evidence"]["engine_commit"], REVIEWED_RULE_ENGINE)
        self.assertEqual(complete["evidence"]["output"], sha("built|completed"))
        self.assertFalse(self.checkpoint().exists())
        self.assertFalse(paths.completion_start_path(STORE_ID, root=self.artifacts).exists())
        with patch.object(register, "complete_publication", return_value=None):
            self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_a_resumed_completion_takes_a_newer_validator(self) -> None:
        self.interrupt()
        self.execute("complete")
        self.engine_commit = NEWER
        for step in self.steps()[1:]:
            self.execute(step.name)
        self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_changed_inputs_refuse(self) -> None:
        self.interrupt()
        (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
        self.assert_not_resumed("not the content it started from")

    def test_another_plan_refuses(self) -> None:
        self.interrupt()
        build = yaml.safe_load((self.b.root / "build.yaml").read_text())
        build["complete"]["options"]["max-components"] = 100
        (self.b.root / "build.yaml").write_text(yaml.safe_dump(build))
        self.b = self.reload(self.b)
        self.assert_not_resumed("started from another plan")

    def test_a_checkpoint_without_its_start_record_refuses(self) -> None:
        self.interrupt()
        paths.completion_start_path(STORE_ID, root=self.artifacts).unlink()
        with self.assertRaisesRegex(run.ResumeRefusedError, "no record of starting it") as refused:
            self.execute("complete")
        self.assertNotIn("force", str(refused.exception))
        self.assertTrue(self.checkpoint().is_dir())

    def test_a_checkpoint_the_superseded_engine_started_refuses(self) -> None:
        self.engine_commit = OLD
        with self.assertRaisesRegex(ReleaseIdentityError, "not an engine reviewed"):
            self.execute("complete")
        # One it started outside this guard, under today's engine: not the engine that started it.
        self.engine_commit = REVIEWED_RULE_ENGINE
        self.interrupt()
        start = paths.completion_start_path(STORE_ID, root=self.artifacts)
        started = json.loads(start.read_text())
        run.write_record_atomically({**started, "opengwasdb_rev": OLD}, start)
        self.assert_not_resumed(f"which opengwasdb {OLD} started")
        # And under the engine that started it, the review refuses it before anything is read.
        self.engine_commit = OLD
        self.assert_not_resumed("not an engine reviewed")


class TestACompletionStoppedAfterItsEngineExited(CompletionSequence):
    """A Hybrid completion stopped after its engine exited is reused only on a verified receipt (#627).

    The engine has written its destination and removed its checkpoint, so a
    fresh `complete-hybrid` would be refused there and nothing is left to
    resume. Its start record (plan, engine, input content) outlives the
    engine until Snakemake has recorded the step. Only once the step's own
    checks have passed after the exit (the inputs read again, the output
    digested) does it gain the verified receipt (`verified`), before the
    success record is written. A retry as the workflow runs it (`resume`)
    records that output, without running the engine again, only when the
    receipt is there and the staged Store still has the digest it names. An
    exit whose checks were rejected or never finished leaves no receipt: the
    output is set aside, kept, and the completion starts again from the same
    plan, so under the same release id, whatever its inputs read now. A
    retry refuses, keeping everything, when the plan, engine or input content
    differs, or the staged Store is not what its receipt verified. Nothing
    is deleted or overwritten.
    """

    def start(self) -> Path:
        return paths.completion_start_path(STORE_ID, root=self.artifacts)

    def complete_record(self) -> Path:
        return paths.record_path(STORE_ID, "complete", root=self.artifacts)

    def asides(self) -> list[Path]:
        return sorted(self.partial().parent.glob(f"{self.partial().name}.set-aside-*"))

    def assert_stopped(self) -> None:
        self.assertFalse(self.complete_record().exists())
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed")
        self.assertFalse(paths.completion_checkpoint_path(STORE_ID, root=self.artifacts).exists())
        self.assertTrue(self.start().is_file())

    def stop_while_verifying(self) -> None:
        with patch.object(release_identity, "producer_evidence", side_effect=Interrupted("verifying")), \
                self.assertRaises(Interrupted):
            self.execute("complete", resume=True)
        self.assert_stopped()
        self.assertNotIn("verified", json.loads(self.start().read_text()))

    def stop_after_verifying(self) -> None:
        """Stopped once the receipt is durable, before the step's success record is."""
        written = run.write_record_atomically

        def stop_at_the_complete_record(record: Any, path: Path) -> None:
            if Path(path) == self.complete_record():
                raise Interrupted("recording")
            written(record, path)

        with patch.object(run, "write_record_atomically", side_effect=stop_at_the_complete_record), \
                self.assertRaises(Interrupted):
            self.execute("complete", resume=True)
        self.assert_stopped()

    def assert_refused(self, pattern: str, data: str = "built|completed") -> None:  # type: ignore[override]
        with self.assertRaisesRegex(run.ResumeRefusedError, pattern) as refused:
            self.execute("complete", resume=True)
        self.assertNotIn("force", str(refused.exception))
        self.assertEqual((self.partial() / "data.bin").read_text(), data)
        self.assertTrue(self.start().is_file())
        self.assertFalse(self.complete_record().exists())
        self.assertEqual(list(self.partial().parent.glob(f"{self.partial().name}.*")), [])

    def assert_ran_again(self, kept: str = "built|completed") -> None:
        """The retry set the unverified output aside, kept, and its engine made the output again."""
        self.assertTrue(self.execute("complete", resume=True).success)
        record = self.record("complete")
        self.assertEqual(record["argv"][1], "complete-hybrid")
        self.assertEqual(record["argv"][record["argv"].index("--release-id") + 1], "OGS-00042-r2-completed")
        self.assertNotIn("recorded on retry", record["stderr"])
        self.assertEqual(record["evidence"]["output"], sha("built|completed"))
        self.assertIn({"path": str(self.panel), "digest": tree_digest(PANEL)}, record["evidence"]["inputs"])
        (aside,) = self.asides()
        self.assertEqual((aside / "data.bin").read_text(), kept)

    def test_the_receipt_is_durable_before_the_success_record_and_binds_the_verified_output(self) -> None:
        self.stop_after_verifying()
        started = json.loads(self.start().read_text())
        self.assertNotIn("exited", started)
        verified = started["verified"]
        self.assertEqual((verified["exit_code"], verified["checkpoint_removed"]), (0, True))
        self.assertEqual(verified["argv"][1], "complete-hybrid")
        self.assertEqual(verified["opengwasdb_rev"], REVIEWED_RULE_ENGINE)
        self.assertEqual(verified["evidence"]["output"], sha("built|completed"))
        self.assertEqual(verified["evidence"]["inputs"], started["inputs"])
        self.assertEqual(verified["evidence"]["argv"], verified["argv"])

    def test_a_rejected_output_is_never_adopted_when_its_inputs_are_restored(self) -> None:
        """The panel is replaced after the start read it; the engine reads the replacement (#627 review)."""
        failed = self.execute("complete", resume=True, FAKE_REPLACE_PANEL="complete-hybrid")
        self.assertFalse(failed.success)
        self.assertIn("changed while the step ran", failed.stderr)
        self.assertNotIn("evidence", self.record("complete"))
        self.assertNotIn("verified", json.loads(self.start().read_text()))
        # Snakemake removes a failed job's record; the operator puts the panel back.
        self.complete_record().unlink()
        write_tree(self.panel, PANEL)
        self.assert_ran_again(kept="built|panel-v2|completed")
        for step in self.steps()[1:]:
            self.assertTrue(self.execute(step.name).success, step.name)
        with patch.object(register, "complete_publication", return_value=None):
            self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual(json.loads(self.marker().read_text())["identity"]["content_digest"],
                         sha("built|completed|overview"))

    def test_a_rejected_output_with_its_inputs_still_changed_refuses_and_is_kept(self) -> None:
        self.assertFalse(self.execute("complete", resume=True, FAKE_REPLACE_PANEL="complete-hybrid").success)
        self.complete_record().unlink()
        self.assert_refused("not the content it started from", data="built|panel-v2|completed")

    def test_a_stop_while_verifying_leaves_no_receipt_and_the_retry_runs_again(self) -> None:
        self.stop_while_verifying()
        self.assert_ran_again()

    def test_a_stop_before_the_receipt_is_written_leaves_none(self) -> None:
        with patch.object(run, "_record_verified_completion", side_effect=Interrupted("verified")), \
                self.assertRaises(Interrupted):
            self.execute("complete", resume=True)
        self.assert_stopped()
        self.assertNotIn("verified", json.loads(self.start().read_text()))
        self.assert_ran_again()

    def test_an_exit_only_record_written_before_receipts_is_not_reused(self) -> None:
        self.stop_while_verifying()
        started = json.loads(self.start().read_text())
        started["exited"] = {"exit_code": 0, "checkpoint_removed": True, "argv": [], "opengwasdb_rev":
                             started["opengwasdb_rev"]}
        run.write_record_atomically(started, self.start())
        self.assert_ran_again()

    def test_a_retry_records_the_verified_output_without_running_the_engine_again(self) -> None:
        self.stop_after_verifying()
        reads: list[Any] = []
        evidence = release_identity.input_evidence

        def counted(inputs: Any, **kwargs: Any) -> Any:
            reads.append(list(inputs))
            return evidence(reads[-1], **kwargs)

        # The engine would fail if it ran again (`FAKE_FAIL`), and would refuse the destination anyway.
        with patch.object(release_identity, "input_evidence", side_effect=counted):
            self.assertTrue(self.execute("complete", resume=True, FAKE_FAIL="complete-hybrid").success)
        self.assertEqual(len(reads), 1)
        record = self.record("complete")
        self.assertEqual(record["argv"][1], "complete-hybrid")
        self.assertIn("recorded on retry", record["stderr"])
        self.assertEqual(record["evidence"], json.loads(self.start().read_text())["verified"]["evidence"])
        self.assertEqual(record["evidence"]["output"], sha("built|completed"))
        self.assertIn({"path": str(self.panel), "digest": tree_digest(PANEL)}, record["evidence"]["inputs"])
        self.assertEqual(self.asides(), [])
        for step in self.steps()[1:]:
            self.assertTrue(self.execute(step.name).success, step.name)
        self.assertFalse(self.start().exists())
        with patch.object(register, "complete_publication", return_value=None):
            self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_the_receipt_outlives_a_success_snakemake_never_acknowledged(self) -> None:
        """Snakemake removes a job's output when the job fails after it wrote it; the receipt stays (#627)."""
        self.assertTrue(self.execute("complete", resume=True).success)
        self.assertEqual(json.loads(self.start().read_text())["verified"]["evidence"],
                         self.record("complete")["evidence"])
        # The job's worker dies before Snakemake records the job, so Snakemake removes `complete.json`.
        self.complete_record().unlink()
        self.assertTrue(self.execute("complete", resume=True, FAKE_FAIL="complete-hybrid").success)
        self.assertEqual(self.record("complete")["evidence"]["output"], sha("built|completed"))
        self.assertEqual(list(self.partial().parent.glob(f"{self.partial().name}.*")), [])
        self.assertTrue(self.start().is_file())
        # Snakemake runs the next job only once it has recorded this one: that is the acknowledgement.
        self.assertTrue(self.execute(self.steps()[1].name).success)
        self.assertFalse(self.start().exists())

    def test_changed_output_after_verification_refuses_and_is_kept(self) -> None:
        self.assertTrue(self.execute("complete", resume=True).success)
        self.complete_record().unlink()
        (self.partial() / "data.bin").write_text("built|completed|changed")
        self.assert_refused("not the output its receipt verified", data="built|completed|changed")

    def test_a_receipt_that_does_not_bind_its_checks_refuses(self) -> None:
        def mutate(change: Any) -> None:
            self.setUp()
            self.stop_after_verifying()
            started = json.loads(self.start().read_text())
            change(started["verified"])
            run.write_record_atomically(started, self.start())

        changes = {
            "a failed exit": lambda v: v.update(exit_code=1),
            "a checkpoint left": lambda v: v.update(checkpoint_removed=False),
            "another engine": lambda v: v.update(opengwasdb_rev=UNKNOWN),
            "another argv": lambda v: v["evidence"].update(argv=[*v["argv"], "--x"]),
            "another rule": lambda v: v["evidence"].update(rule="another.rule"),
            "other inputs": lambda v: v["evidence"].update(inputs=[]),
            "another output": lambda v: v["evidence"].update(output=sha("other")),
            "no evidence": lambda v: v.pop("evidence"),
        }
        for name, change in changes.items():
            with self.subTest(receipt=name):
                mutate(change)
                self.assert_refused("receipt")
        with self.subTest(receipt="not a mapping"):
            self.setUp()
            self.stop_after_verifying()
            started = json.loads(self.start().read_text())
            run.write_record_atomically({**started, "verified": "yes"}, self.start())
            self.assert_refused("receipt")

    def test_changed_inputs_after_verification_refuse_and_keep_the_output(self) -> None:
        for stop in (self.stop_while_verifying, self.stop_after_verifying):
            with self.subTest(stopped=stop.__name__):
                self.setUp()
                stop()
                (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
                self.assert_refused("not the content it started from")

    def test_changed_inputs_after_an_unacknowledged_success_refuse(self) -> None:
        self.assertTrue(self.execute("complete", resume=True).success)
        self.complete_record().unlink()
        (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
        self.assert_refused("not the content it started from")

    def test_another_plan_or_engine_after_verification_refuses(self) -> None:
        for change in ("plan", "engine"):
            with self.subTest(change=change):
                self.setUp()
                self.stop_after_verifying()
                started = json.loads(self.start().read_text())
                if change == "plan":
                    started["planned_argv"] = [*started["planned_argv"], "--max-components", "100"]
                else:
                    started["opengwasdb_rev"] = started["verified"]["opengwasdb_rev"] = UNKNOWN
                run.write_record_atomically(started, self.start())
                self.assert_refused("another plan" if change == "plan" else f"opengwasdb {UNKNOWN}")

    def test_another_reviewed_engine_than_the_one_that_started_it_refuses(self) -> None:
        # Were the receipt to name two engines for the rule, one completion is still written by one.
        self.stop_after_verifying()
        with patch.object(release_identity, "reviewed_producers", return_value={RULE: frozenset({
                REVIEWED_RULE_ENGINE, NEWER})}):
            self.engine_commit = NEWER
            self.assert_refused(f"opengwasdb {REVIEWED_RULE_ENGINE} started it, not opengwasdb {NEWER}")

    def test_a_staged_store_no_start_record_explains_is_kept(self) -> None:
        # An acknowledged completion's start record is gone; running it again over its output is refused.
        self.assertTrue(self.execute("complete", resume=True).success)
        self.assertTrue(self.execute(self.steps()[1].name).success)
        self.complete_record().unlink()
        self.assertFalse(self.start().exists())
        with self.assertRaisesRegex(run.ResumeRefusedError, "no record of starting") as refused:
            self.execute("complete", resume=True)
        self.assertNotIn("force", str(refused.exception))
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|overview")

    def test_a_fresh_start_reads_its_inputs_once_before_the_engine_runs(self) -> None:
        reads: list[list[str]] = []
        at_launch: list[int] = []
        evidence, supervised = release_identity.input_evidence, run._supervised_command

        def counted(inputs: Any, **kwargs: Any) -> Any:
            inputs = list(inputs)
            reads.append([str(p) for p in inputs])
            return evidence(inputs, **kwargs)

        def launched(*args: Any) -> Any:
            at_launch.append(len(reads))
            return supervised(*args)

        with patch.object(release_identity, "input_evidence", side_effect=counted), \
                patch.object(run, "_supervised_command", side_effect=launched):
            self.assertTrue(self.execute("complete", resume=True).success)
        self.assertEqual(at_launch, [1])
        self.assertIn(str(self.panel), reads[0])


class TestACompletionStoppedBeforeItsCheckpointWent(CompletionSequence):
    """A Hybrid completion stopped between committing its destination and removing its checkpoint (#627).

    The engine renames its destination into place, then removes its
    checkpoint. Stopped between the two, both stand: a resume would meet the
    destination its staging refuses, and a fresh start the checkpoint, which
    its removal may already have reached in part. Nothing stores can read
    says whether what is left of it is intact (ADR 0023), so a retry is held
    first to the start record (plan, engine, review, the input content just
    read), and anything else refuses with both kept where they are.
    Verified, both are set aside, kept, and the completion starts again from
    the same plan, so under the same `--release-id`. A checkpoint with no
    destination beside it is an ordinary interruption, and resumes
    (`TestAnInterruptedHybridCompletionResumes`).
    """

    #: How the engine's checkpoint removal can be stopped once its destination is committed.
    STOPS = {
        "FAKE_STOP_BEFORE_CLEANUP": {"build_params.json", "panel-read-version", "blocks/0.done"},
        "FAKE_STOP_PARTWAY_CLEANUP": {"build_params.json", "blocks/0.done"},
        "FAKE_STOP_MID_CLEANUP": {"panel-read-version", "blocks/0.done"},
    }

    def checkpoint(self) -> Path:
        return paths.completion_checkpoint_path(STORE_ID, root=self.artifacts)

    def start(self) -> Path:
        return paths.completion_start_path(STORE_ID, root=self.artifacts)

    def asides(self, path: Path) -> list[Path]:
        return sorted(path.parent.glob(f"{path.name}.set-aside-*"))

    @staticmethod
    def files(directory: Path) -> set[str]:
        return {str(p.relative_to(directory)) for p in directory.rglob("*") if p.is_file()}

    def stop(self, how: str = "FAKE_STOP_BEFORE_CLEANUP") -> None:
        self.assertFalse(self.execute("complete", resume=True, **{how: "complete-hybrid"}).success)
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed")
        self.assertEqual(self.files(self.checkpoint()), self.STOPS[how])
        self.assertTrue(self.start().is_file())

    def assert_kept(self, pattern: str) -> None:
        with self.assertRaisesRegex(run.ResumeRefusedError, pattern) as refused:
            self.execute("complete", resume=True)
        self.assertNotIn("force", str(refused.exception))
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed")
        self.assertEqual(self.files(self.checkpoint()), self.STOPS["FAKE_STOP_BEFORE_CLEANUP"])
        self.assertEqual(self.asides(self.partial()) + self.asides(self.checkpoint()), [])

    def test_a_verified_retry_keeps_both_aside_and_starts_again_under_the_same_identity(self) -> None:
        for how, left in self.STOPS.items():
            with self.subTest(stopped=how):
                self.setUp()
                self.stop(how)
                planned = json.loads(self.start().read_text())["planned_argv"]
                self.assertTrue(self.execute("complete", resume=True).success)
                complete = self.record("complete")
                self.assertEqual(complete["argv"][1], "complete-hybrid")
                self.assertEqual(complete["argv"][complete["argv"].index("--release-id") + 1],
                                 "OGS-00042-r2-completed")
                self.assertEqual(complete["evidence"]["output"], sha("built|completed"))
                (aside,) = self.asides(self.partial())
                self.assertEqual((aside / "data.bin").read_text(), "built|completed")
                (kept,) = self.asides(self.checkpoint())
                self.assertEqual(self.files(kept), left)
                self.assertFalse(self.checkpoint().exists())
                self.assertEqual(json.loads(self.start().read_text())["planned_argv"], planned)
                for step in self.steps()[1:]:
                    self.assertTrue(self.execute(step.name).success, step.name)
                with patch.object(register, "complete_publication", return_value=None):
                    self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")

    def retry_stopped_between_the_moves(self) -> None:
        """A retry stopped after its first set-aside rename, before its second: one path is left in place."""
        renamed = Path.rename
        moves: list[Path] = []

        def stop_at_the_second(path: Path, target: Any) -> Any:
            if ".set-aside-" in str(target):
                moves.append(path)
                if len(moves) == 2:
                    raise Interrupted("between the moves")
            return renamed(path, target)

        with patch.object(Path, "rename", stop_at_the_second), self.assertRaises(Interrupted):
            self.execute("complete", resume=True)
        self.assertEqual(len(moves), 2)

    def test_a_retry_stopped_between_its_moves_is_retried_without_resuming_the_checkpoint(self) -> None:
        """The checkpoint goes aside first, so a stop leaves only the staged Store, an unverified output (#627 review)."""
        self.stop("FAKE_STOP_PARTWAY_CLEANUP")
        started = json.loads(self.start().read_text())
        self.retry_stopped_between_the_moves()
        self.assertFalse(self.checkpoint().exists())
        (kept,) = self.asides(self.checkpoint())
        self.assertEqual(self.files(kept), self.STOPS["FAKE_STOP_PARTWAY_CLEANUP"])
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed")
        # Retried again, and stopped again while verifying: the output is still unverified, kept.
        with patch.object(release_identity, "producer_evidence", side_effect=Interrupted("verifying")), \
                self.assertRaises(Interrupted):
            self.execute("complete", resume=True)
        self.assertNotIn("verified", json.loads(self.start().read_text()))
        # An ordinary retry then starts again: never a resume of the partly removed checkpoint.
        self.assertTrue(self.execute("complete", resume=True).success)
        complete = self.record("complete")
        self.assertEqual(complete["argv"][1], "complete-hybrid")
        self.assertEqual(complete["argv"][complete["argv"].index("--release-id") + 1], "OGS-00042-r2-completed")
        self.assertEqual(complete["evidence"]["inputs"], started["inputs"])
        self.assertEqual(complete["evidence"]["output"], sha("built|completed"))
        asides = self.asides(self.partial())
        self.assertEqual(len(asides), 2)
        self.assertTrue(all((aside / "data.bin").read_text() == "built|completed" for aside in asides))
        self.assertEqual(self.asides(self.checkpoint()), [kept])
        self.assertEqual(self.files(kept), self.STOPS["FAKE_STOP_PARTWAY_CLEANUP"])
        for step in self.steps()[1:]:
            self.assertTrue(self.execute(step.name).success, step.name)
        with patch.object(register, "complete_publication", return_value=None):
            self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_retries_in_the_same_second_keep_every_set_aside_output(self) -> None:
        self.stop("FAKE_STOP_PARTWAY_CLEANUP")
        with patch.object(run, "utc_stamp", return_value="20261220T000000Z"):
            self.retry_stopped_between_the_moves()
            with patch.object(release_identity, "producer_evidence", side_effect=Interrupted("verifying")), \
                    self.assertRaises(Interrupted):
                self.execute("complete", resume=True)
            self.assertTrue(self.execute("complete", resume=True).success)
        self.assertEqual([aside.name for aside in self.asides(self.partial())], [
            "store.opengwasdb.partial.set-aside-20261220T000000Z",
            "store.opengwasdb.partial.set-aside-20261220T000000Z-2"])
        self.assertTrue(all((aside / "data.bin").read_text() == "built|completed"
                            for aside in self.asides(self.partial())))

    def test_after_a_stop_between_the_moves_changed_inputs_still_refuse_and_keep_the_output(self) -> None:
        self.stop("FAKE_STOP_PARTWAY_CLEANUP")
        self.retry_stopped_between_the_moves()
        (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
        with self.assertRaisesRegex(run.ResumeRefusedError, "not the content it started from") as refused:
            self.execute("complete", resume=True)
        self.assertNotIn("force", str(refused.exception))
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed")
        self.assertEqual(self.asides(self.partial()), [])
        self.assertEqual(len(self.asides(self.checkpoint())), 1)

    def test_an_ordinary_checkpoint_missing_its_attestation_is_refused_by_its_engine_and_kept(self) -> None:
        # With no destination beside it, a checkpoint is resumed as it is: its engine judges it.
        self.assertFalse(self.execute("complete", resume=True, FAKE_INTERRUPT="complete-hybrid").success)
        (self.checkpoint() / "panel-read-version").unlink()
        failed = self.execute("complete", resume=True)
        self.assertFalse(failed.success)
        self.assertEqual(failed.argv[1], "complete-hybrid-resume")
        self.assertIn("no panel attestation", failed.stderr)
        self.assertEqual(self.files(self.checkpoint()), {"build_params.json", "blocks/0.done"})
        self.assertEqual(self.asides(self.checkpoint()), [])

    def test_changed_inputs_refuse_before_anything_moves(self) -> None:
        self.stop()
        (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
        self.assert_kept("not the content it started from")

    def test_another_plan_engine_or_no_start_record_refuses_before_anything_moves(self) -> None:
        for change, pattern in (("plan", "another plan"), ("engine", f"opengwasdb {UNKNOWN} started it"),
                                ("record", "no record of starting the completion")):
            with self.subTest(change=change):
                self.setUp()
                self.stop()
                started = json.loads(self.start().read_text())
                if change == "record":
                    self.start().unlink()
                else:
                    if change == "plan":
                        started["planned_argv"] = [*started["planned_argv"], "--max-components", "100"]
                    else:
                        started["opengwasdb_rev"] = UNKNOWN
                    run.write_record_atomically(started, self.start())
                self.assert_kept(pattern)

    def test_a_retry_reads_its_inputs_once(self) -> None:
        for how in ("FAKE_INTERRUPT", "FAKE_STOP_BEFORE_CLEANUP"):
            with self.subTest(stopped=how):
                self.setUp()
                if how == "FAKE_INTERRUPT":
                    self.assertFalse(self.execute("complete", resume=True, FAKE_INTERRUPT="complete-hybrid").success)
                else:
                    self.stop(how)
                reads: list[list[str]] = []
                at_launch: list[int] = []
                evidence, supervised = release_identity.input_evidence, run._supervised_command

                def counted(inputs: Any, **kwargs: Any) -> Any:
                    inputs = list(inputs)
                    reads.append([str(p) for p in inputs])
                    return evidence(inputs, **kwargs)

                def launched(*args: Any) -> Any:
                    at_launch.append(len(reads))
                    return supervised(*args)

                with patch.object(release_identity, "input_evidence", side_effect=counted), \
                        patch.object(run, "_supervised_command", side_effect=launched):
                    self.assertTrue(self.execute("complete", resume=True).success)
                self.assertEqual(self.record("complete")["argv"][1],
                                 "complete-hybrid-resume" if how == "FAKE_INTERRUPT" else "complete-hybrid")
                self.assertEqual(at_launch, [1])
                self.assertIn(str(self.panel), reads[0])


class TestAnUnfinishedAttemptIsHeldToItsStartRecord(CompletionSequence):
    """An unfinished gated Hybrid attempt is held to its start record however much of it is left (#627 review).

    The start record lasts until Snakemake has recorded the step, whatever
    happened to the staged Store and checkpoint: a retry stopped before its
    engine launched, or once it had set them aside, leaves neither, and the
    next ordinary retry is still held to the plan, the reviewed engine and
    the input content the record names before anything replaces it. Changed
    inputs refuse, keeping the record and every set-aside copy; restored, the
    same attempt continues under the same release id. A deliberate change
    starts afresh only by the existing explicit routes: the operator moves
    the start record aside, or a forced run's preflight discards it.
    """

    def start(self) -> Path:
        return paths.completion_start_path(STORE_ID, root=self.artifacts)

    def asides(self) -> list[Path]:
        stage = self.partial().parent
        return sorted(stage.glob(f"{self.partial().name}.set-aside-*")) + sorted(
            stage.glob(".store.opengwasdb.partial.checkpoint.set-aside-*"))

    def stop_before_launch(self) -> None:
        def stop(name: str) -> None:
            if name == "complete-started":
                raise Interrupted(name)

        with patch.object(run, "fault_boundary", side_effect=stop), self.assertRaises(Interrupted):
            self.execute("complete", resume=True)

    def stop_after_both_moves(self) -> None:
        """Stopped once a retry has set the destination and the checkpoint aside, before its engine launched."""
        self.assertFalse(self.execute("complete", resume=True, FAKE_STOP_BEFORE_CLEANUP="complete-hybrid").success)
        # Snakemake removes a failed job's record.
        paths.record_path(STORE_ID, "complete", root=self.artifacts).unlink()
        moved = run._retry_over_committed_destination

        def then_stop(*args: Any, **kwargs: Any) -> None:
            moved(*args, **kwargs)
            raise Interrupted("after both moves")

        with patch.object(run, "_retry_over_committed_destination", side_effect=then_stop), \
                self.assertRaises(Interrupted):
            self.execute("complete", resume=True)

    def stop_after_setting_unverified_output_aside(self) -> None:
        """Stopped once a retry has set an unverified output aside, before its engine launched."""
        with patch.object(release_identity, "producer_evidence", side_effect=Interrupted("verifying")), \
                self.assertRaises(Interrupted):
            self.execute("complete", resume=True)
        retried = run._retry_after_engine_exit

        def then_stop(*args: Any, **kwargs: Any) -> Any:
            self.assertIsNone(retried(*args, **kwargs))
            raise Interrupted("after setting it aside")

        with patch.object(run, "_retry_after_engine_exit", side_effect=then_stop), self.assertRaises(Interrupted):
            self.execute("complete", resume=True)

    STOPS = ("stop_before_launch", "stop_after_both_moves", "stop_after_setting_unverified_output_aside")

    def stopped(self, how: str) -> tuple[bytes, list[Path]]:
        getattr(self, how)()
        self.assertFalse(self.partial().exists())
        self.assertFalse(paths.completion_checkpoint_path(STORE_ID, root=self.artifacts).exists())
        self.assertFalse(paths.record_path(STORE_ID, "complete", root=self.artifacts).exists())
        return self.start().read_bytes(), self.asides()

    def test_changed_inputs_refuse_however_little_of_the_attempt_is_left(self) -> None:
        for how in self.STOPS:
            with self.subTest(stopped=how):
                self.setUp()
                started, asides = self.stopped(how)
                (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
                with self.assertRaisesRegex(run.ResumeRefusedError, "not the content it started from") as refused:
                    self.execute("complete", resume=True)
                self.assertNotIn("force", str(refused.exception))
                self.assertIn(str(self.start()), str(refused.exception))
                self.assertEqual(self.start().read_bytes(), started)
                self.assertEqual(self.asides(), asides)
                self.assertFalse(self.partial().exists())
                self.assertFalse(paths.record_path(STORE_ID, "complete", root=self.artifacts).exists())

    def test_another_plan_or_engine_refuses_however_little_of_the_attempt_is_left(self) -> None:
        for change, pattern in (("plan", "another plan"), ("engine", f"opengwasdb {UNKNOWN} started it"),
                                ("unreadable", "no record of starting the completion"),
                                ("unfinished receipt", "not the content it started from")):
            with self.subTest(change=change):
                self.setUp()
                self.stop_after_both_moves()
                started = json.loads(self.start().read_text())
                if change == "plan":
                    started["planned_argv"] = [*started["planned_argv"], "--max-components", "100"]
                elif change == "engine":
                    started["opengwasdb_rev"] = UNKNOWN
                elif change == "unfinished receipt":
                    # A receipt that does not say plainly its engine finished, as an exit that left its checkpoint.
                    started["verified"] = {"exit_code": 0, "checkpoint_removed": False, "argv": started["planned_argv"],
                                           "opengwasdb_rev": started["opengwasdb_rev"], "evidence": {}}
                    (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
                if change == "unreadable":
                    self.start().write_text("{")
                else:
                    run.write_record_atomically(started, self.start())
                kept = self.start().read_bytes()
                with self.assertRaisesRegex(run.ResumeRefusedError, pattern):
                    self.execute("complete", resume=True)
                self.assertEqual(self.start().read_bytes(), kept)

    def test_restored_inputs_continue_the_same_attempt_under_its_release_id(self) -> None:
        for how in self.STOPS:
            with self.subTest(stopped=how):
                self.setUp()
                started, asides = self.stopped(how)
                recorded = json.loads(started)["inputs"]
                (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
                with self.assertRaises(run.ResumeRefusedError):
                    self.execute("complete", resume=True)
                write_tree(self.panel, PANEL)
                self.assertTrue(self.execute("complete", resume=True).success)
                complete = self.record("complete")
                self.assertEqual(complete["argv"][1], "complete-hybrid")
                self.assertEqual(complete["argv"][complete["argv"].index("--release-id") + 1],
                                 "OGS-00042-r2-completed")
                self.assertEqual(complete["evidence"]["inputs"], recorded)
                self.assertEqual(self.asides(), asides)
                for step in self.steps()[1:]:
                    self.assertTrue(self.execute(step.name).success, step.name)
                with patch.object(register, "complete_publication", return_value=None):
                    self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")

    def test_a_deliberate_change_starts_afresh_only_by_an_explicit_reset(self) -> None:
        for reset in ("moved aside", "forced", "finished output moved aside"):
            with self.subTest(reset=reset):
                self.setUp()
                if reset == "finished output moved aside":
                    # A finished attempt: its receipt verified its output, which its operator moves aside.
                    self.assertTrue(self.execute("complete", resume=True).success)
                    self.assertIn("verified", json.loads(self.start().read_text()))
                    paths.record_path(STORE_ID, "complete", root=self.artifacts).unlink()
                    self.partial().rename(self.td / "candidate")
                else:
                    self.stop_after_both_moves()
                (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
                if reset == "moved aside":
                    kept = self.start().with_name(self.start().name + ".set-aside")
                    self.start().rename(kept)
                elif reset == "forced":
                    run.prepare_release_run([(self.artifacts, STORE_ID)], forced=frozenset({STORE_ID}),
                                            completing={STORE_ID}, registry_root=self.td / "stores")
                self.assertTrue(self.execute("complete", resume=True).success)
                inputs = self.record("complete")["evidence"]["inputs"]
                self.assertIn({"path": str(self.panel), "digest": tree_digest({"EUR/1/block.bin": b"panel-v2"})},
                              inputs)


class TestAnInterruptedInPlaceStepIsRecoveredByHand(CompletionSequence):
    """A post step stopped part-way through writing the staged Store in place is not continued (#627 review).

    The Clumps step writes the staged Store in place, so a stopped one leaves
    bytes no evidence describes: they are neither what the completion left
    nor what a finished clump would. Nothing restores them, and no copy is
    kept before each post step. The next run refuses before any step or
    registration reads them, and keeps them; recovery is manual (ADR 0045,
    amendment of 17 Dec 2026): the operator moves the staged Store and the
    completion's record aside, kept, and the completion is made again from
    its plan under the same release id. Other Stores are not touched.
    """

    CLUMPS = True
    #: The step whose evidence the staged Store is held to once the clump is stopped.
    LAST = "complete"

    def setUp(self) -> None:
        super().setUp()
        self.other = paths.store_path("OGS-00043", root=self.artifacts)
        fake_store(self.other, "OGS-00043-r1", "other", store_id="OGS-00043")

    def tree(self, root: Path) -> dict[str, bytes]:
        return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}

    def interrupt_the_clump(self) -> None:
        self.assertTrue(self.execute("complete", resume=True).success)
        for step in self.steps()[1:]:
            if step.name == "completion-clump":
                break
            self.assertTrue(self.execute(step.name).success, step.name)
        self.assertFalse(self.execute("completion-clump", FAKE_INTERRUPT="clump").success)
        # Snakemake removes a failed job's record.
        paths.record_path(STORE_ID, "completion-clump", root=self.artifacts).unlink()
        self.assertEqual((self.partial() / "data.bin").read_text(), f"{self.made()}|clu")

    def made(self) -> str:
        """What the steps before the clump left."""
        return "built|completed|rho" if self.RHO else "built|completed"

    def refusal(self) -> str:
        with self.assertRaisesRegex(ReleaseIdentityError, f"not what step '{self.LAST}', its last evidenced step, "
                                                          "left") as refused:
            run.prepare_release_run([(self.artifacts, STORE_ID)], completing={STORE_ID},
                                    registry_root=self.td / "stores")
        return str(refused.exception)

    def named(self, message: str) -> list[Path]:
        """The records a refusal names, among every record of the release and the completion's start record."""
        records = paths.records_dir(STORE_ID, root=self.artifacts)
        return [p for p in [*sorted(records.glob("*.json")), paths.completion_start_path(STORE_ID, root=self.artifacts)]
                if str(p) in message]

    def follow(self, message: str) -> Path:
        """Move aside, kept, the staged Store and exactly the records the refusal names."""
        kept = self.td / "recovery"
        kept.mkdir()
        for path in [self.partial(), *self.named(message)]:
            path.rename(kept / path.name)
        return kept

    def test_the_refusal_names_every_surviving_record_of_the_completion_phase_and_no_build_record(self) -> None:
        self.interrupt_the_clump()
        records = paths.records_dir(STORE_ID, root=self.artifacts)
        phase = {p for p in records.glob("*.json") if p.stem == "complete" or p.stem.startswith("completion-")}
        self.assertEqual(set(self.named(self.refusal())), phase)
        self.assertEqual({p.stem for p in phase}, {"complete", "completion-rho"} if self.RHO else {"complete"})

    def test_the_next_run_refuses_before_registration_and_keeps_the_uncertain_bytes(self) -> None:
        other = self.tree(self.other)
        self.interrupt_the_clump()
        uncertain = self.tree(self.partial())
        message = self.refusal()
        self.assertNotIn("force", message)
        for route in (str(self.partial()), "moves the staged Store aside",
                      str(paths.record_path(STORE_ID, "complete", root=self.artifacts)), "same release id"):
            self.assertIn(route, message)
        self.assert_refused("completion-clump", live="built")
        self.assertEqual(self.tree(self.partial()), uncertain)
        self.assertEqual(self.tree(self.other), other)

    def test_the_manual_route_makes_the_completion_again_under_its_release_id(self) -> None:
        other = self.tree(self.other)
        self.interrupt_the_clump()
        uncertain = self.tree(self.partial())
        inputs = self.record("complete")["evidence"]["inputs"]
        message = self.refusal()
        named = {p: p.read_bytes() for p in self.named(message)}
        kept = self.follow(message)
        run.prepare_release_run([(self.artifacts, STORE_ID)], completing={STORE_ID}, registry_root=self.td / "stores")
        self.assertTrue(self.execute("complete", resume=True).success)
        for step in self.steps()[1:]:
            self.assertTrue(self.execute(step.name).success, step.name)
        self.assertEqual(self.record("complete")["argv"][1], "complete-hybrid")
        self.assertEqual(self.record("complete")["evidence"]["inputs"], inputs)
        self.assertEqual(self.register_completion()["observed"]["release_id"], "OGS-00042-r2-completed")
        self.assertEqual((self.live() / "data.bin").read_text(), f"{self.made()}|clump|overview")
        self.assertEqual(self.tree(kept / self.partial().name), uncertain)
        self.assertEqual({p: (kept / p.name).read_bytes() for p in named}, named)
        self.assertEqual(self.tree(self.other), other)


class TestAnInterruptedClumpAfterRhoIsRecoveredByHand(TestAnInterruptedInPlaceStepIsRecoveredByHand):
    """As OGS-00011 runs them: Rho writes the staged Store in place, then Clumps is stopped part-way (#627 review).

    Rho's record survives the stopped clump, so the route names it too: kept
    in place, it would let the workflow skip Rho and run Clumps on the
    missing Store.
    """

    RHO = True
    LAST = "completion-rho"


class TestAChangedStagedCompletionNamesItsStartRecord(TestAnInterruptedInPlaceStepIsRecoveredByHand):
    """The same refusal before any post step ran: the completion's start record survives, and is named (#627 review).

    Its verified receipt is the evidence of what made the staged Store, so
    the route keeps it, moved aside with the rest, rather than leaving the
    fresh start to replace it. `register` gives the same route.
    """

    def interrupt_the_clump(self) -> None:
        self.assertTrue(self.execute("complete", resume=True).success)
        with open(self.partial() / "data.bin", "a", encoding="utf-8") as handle:
            handle.write("|changed")
        self.assertIn("verified", json.loads(paths.completion_start_path(STORE_ID, root=self.artifacts).read_text()))

    def test_the_refusal_names_every_surviving_record_of_the_completion_phase_and_no_build_record(self) -> None:
        self.interrupt_the_clump()
        self.assertEqual(self.named(self.refusal()), [
            paths.record_path(STORE_ID, "complete", root=self.artifacts),
            paths.completion_start_path(STORE_ID, root=self.artifacts)])

    def test_the_next_run_refuses_before_registration_and_keeps_the_uncertain_bytes(self) -> None:
        self.interrupt_the_clump()
        self.assertIn("moves the staged Store aside", self.refusal())
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|changed")

    def test_register_gives_the_same_route(self) -> None:
        for how, pattern in (("after the last step", "its last evidenced step, left"),
                             ("before a later step ran on it", "received other content than the step before it")):
            with self.subTest(changed=how):
                self.setUp()
                if how == "after the last step":
                    self.run_completion()
                    with open(self.partial() / "data.bin", "a", encoding="utf-8") as handle:
                        handle.write("|changed")
                else:
                    self.interrupt_the_clump()
                    for step in self.steps()[1:]:
                        self.assertTrue(self.execute(step.name).success, step.name)
                with self.assertRaisesRegex(register.RegisterError, pattern) as refused:
                    self.register_completion()
                message = str(refused.exception)
                self.assertIn("moves the staged Store aside", message)
                records = paths.records_dir(STORE_ID, root=self.artifacts)
                phase = {p for p in records.glob("*.json") if p.stem == "complete" or p.stem.startswith("completion-")}
                self.assertEqual(set(self.named(message)), phase)
                self.assertFalse(self.marker().exists())


class TestTheProducerMustBeReviewedAndEvidenced(CompletionSequence):
    """An engine that is not reviewed, or cannot evidence its work, never starts; its older output is kept."""

    def stale(self) -> None:
        fake_store(self.partial(), "OGS-00042-r2-completed", "older output")

    def assert_not_started(self, pattern: str) -> None:
        with self.assertRaisesRegex(ReleaseIdentityError, pattern) as refused:
            self.execute("complete")
        self.assertNotIn("force", str(refused.exception))
        self.assertEqual((self.partial() / "data.bin").read_text(), "older output")
        self.assertFalse(paths.record_path(STORE_ID, "complete", root=self.artifacts).exists())

    def test_an_old_an_unknown_or_an_unidentified_engine_is_refused(self) -> None:
        for commit in (OLD, UNKNOWN, "unavailable"):
            with self.subTest(commit=commit):
                self.stale()
                self.engine_commit = commit
                self.assert_not_started(f"opengwasdb {commit} is not an engine reviewed")

    def test_a_reviewed_engine_without_a_content_digest_is_refused(self) -> None:
        self.stale()
        Engine.content_digest = False
        self.assert_not_started("content digest")

    def test_an_input_changed_while_the_completion_ran_fails_the_step_and_keeps_its_output(self) -> None:
        result = self.execute("complete", FAKE_TOUCH_INPUT="1")
        self.assertFalse(result.success)
        self.assertIn("changed while", self.record("complete")["stderr"])
        self.assertNotIn("evidence", self.record("complete"))
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed")

    def test_a_later_step_does_not_start_on_a_store_it_cannot_digest(self) -> None:
        self.execute("complete")
        Engine.content_digest = False
        with self.assertRaisesRegex(ReleaseIdentityError, "content digest"):
            self.execute("completion-overview")
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed")


class TestAcceptanceChecksEveryStage(CompletionSequence):
    """Register accepts the sequence only on evidence of each exact stage, against the plan, at its bytes now."""

    def test_a_record_without_evidence_or_with_a_failed_one_is_refused(self) -> None:
        for name in ("complete", "completion-overview", OBSERVED_VIEW_CHECK_STEP):
            with self.subTest(name=name):
                self.setUp()
                self.run_completion()
                self.rewrite(name, lambda r: r.pop("evidence"))
                self.assert_refused(f"step {name!r}.*no evidence")

    def test_a_tampered_receipt_is_refused(self) -> None:
        tampered = {
            "rule": lambda e: e.__setitem__("rule", "opengwasdb.completion.reference-n.max-reported"),
            "engine": lambda e: e.__setitem__("engine_commit", OLD),
            "plan": lambda e: e["planned_argv"].append("--max-components=500"),
            "argv": lambda e: e["argv"].append("--extra"),
            "incomplete inputs": lambda e: e.__setitem__("inputs", []),
            "input path": lambda e: e["inputs"][0].__setitem__("path", str(self.td / "elsewhere.opengwasdb")),
            "algorithm": lambda e: e["output"].__setitem__("algorithm", "ogstores-content-sha256-v1"),
            "malformed digest": lambda e: e["output"].__setitem__("sha256", "ABC"),
        }
        for what, change in tampered.items():
            with self.subTest(what=what):
                self.setUp()
                self.run_completion()
                self.rewrite("complete", lambda r: change(r["evidence"]))
                self.assert_refused("step 'complete'")

    def test_an_unreviewed_engine_in_the_record_is_refused(self) -> None:
        self.run_completion()
        self.rewrite("complete", lambda r: (r.__setitem__("opengwasdb_rev", OLD),
                                            r["evidence"].__setitem__("engine_commit", OLD)))
        self.assert_refused(f"opengwasdb {OLD} is not an engine reviewed")

    def test_same_name_changed_source_bytes_are_refused(self) -> None:
        self.run_completion()
        (self.source / "data.bin").write_text("BUILT")
        self.assert_refused("inputs", live="BUILT")

    def test_a_same_size_substitution_the_fingerprint_cannot_see_is_refused(self) -> None:
        self.run_completion()
        before = store_info_module.store_info(self.partial(), fingerprint=True)["fingerprint"]
        (self.partial() / "data.bin").write_text("built|completed|OVERVIEW")
        self.assertEqual(store_info_module.store_info(self.partial(), fingerprint=True)["fingerprint"], before)
        self.assert_refused("content")

    def test_bytes_changed_between_two_steps_are_refused(self) -> None:
        self.run_completion(after_complete=lambda: (self.partial() / "data.bin").write_text("built|COMPLETED"))
        self.assert_refused("step 'completion-overview'.*received")

    def test_a_stale_successful_record_of_an_earlier_run_is_refused(self) -> None:
        self.run_completion()
        (self.source / "data.bin").write_text("BUILT-AGAIN")
        self.execute("complete")  # a retry: the later steps' records are the earlier run's
        self.assert_refused("step 'completion-overview'.*received", live="BUILT-AGAIN")


class TestASupersededCompletionIsNeverReused(CompletionSequence):
    """The OGS-00011 case (opengwasdb#579 run review): a successful completion record and its
    staged output, written under the superseded reference-N rule by engine 45ea0397, before
    anything recorded evidence. Its argv is the plan's, so the command alone looks reusable."""

    def superseded(self, **record: Any) -> None:
        write_records(self.b, self.artifacts, "completion", producer=OLD, validator=NEWER)
        fake_store(self.partial(), "OGS-00042-r2-completed", "built|completed-under-45ea0397",
                   dense="OGS-00042-r2-completed", provenance={"source_release_id": "OGS-00042-r2"})
        for name in [s.name for s in self.steps()]:
            self.rewrite(name, lambda r: r.update(record))

    def prepare(self) -> None:
        run.prepare_release_run([(self.artifacts, STORE_ID)], completing={STORE_ID},
                                registry_root=self.td / "stores")

    def test_it_is_refused_at_the_preflight_and_at_register_and_kept(self) -> None:
        self.superseded()
        with self.assertRaisesRegex(ReleaseIdentityError, f"opengwasdb {OLD} is not an engine reviewed"):
            self.prepare()
        self.assert_refused(f"opengwasdb {OLD} is not an engine reviewed")
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed-under-45ea0397")

    def test_a_record_that_does_not_say_plainly_that_it_succeeded_is_no_way_round(self) -> None:
        for malformed in ({"success": 1}, {"success": "true"}, {"exit_code": False}, {"exit_code": None}):
            with self.subTest(malformed=malformed):
                self.setUp()
                self.superseded(**malformed)
                with self.assertRaisesRegex(ReleaseIdentityError, "does not say plainly whether it succeeded"):
                    self.prepare()
                self.assert_refused("does not say plainly whether it succeeded")

    def test_a_malformed_record_of_a_reviewed_run_is_refused_too(self) -> None:
        self.run_completion()
        self.rewrite("completion-overview", lambda r: r.__setitem__("success", 1))
        self.assert_refused("step 'completion-overview'.*does not say plainly whether it succeeded")

    def test_a_failed_record_leaves_the_retry_to_run_it_again(self) -> None:
        self.execute("complete")
        failed = {"step": "completion-overview", "success": False, "exit_code": 1}
        overview = paths.record_path(STORE_ID, "completion-overview", root=self.artifacts)
        run.write_record_atomically(failed, overview)
        self.prepare()  # `complete` is reused; the step that failed runs again
        run.write_record_atomically({**failed, "success": 1}, overview)
        with self.assertRaisesRegex(ReleaseIdentityError, "does not say plainly whether it succeeded"):
            self.prepare()


class TestThePreflightDropsTheRecordsItsRunRewrites(CompletionSequence):
    """The entry point's preflight drops the records its run will write again, as `onstart` does (#627 review).

    A record about to be rewritten cannot vouch for the bytes its rerun will
    start from, so the staged Store is held to the last stage the run keeps.
    """

    CLUMPS = True
    RHO = True

    def prepare(self, *rerun: str) -> None:
        run.prepare_release_run([(self.artifacts, STORE_ID)], completing={STORE_ID}, registry_root=self.td / "stores",
                                rerun=[(str(self.artifacts), STORE_ID, record) for record in rerun])

    def test_a_finished_clump_scheduled_again_is_refused_before_it_runs(self) -> None:
        """As a touched LD Store, or a clump record Snakemake marked incomplete, schedules it again."""
        self.run_completion()
        self.prepare()
        scheduled = ("completion-clump", "completion-overview", "completion-validate")
        with self.assertRaisesRegex(ReleaseIdentityError, "not what step 'completion-rho', its last evidenced step"):
            self.prepare(*scheduled)
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|rho|clump|overview")

    ALL = ("complete", "completion-rho", "completion-clump", "completion-overview", "completion-validate")

    def test_an_ordinary_continuation_and_a_completion_run_again_pass(self) -> None:
        # A completion the run makes again before any post step ran: its start record holds its
        # verified receipt, which the retry continues from, so it is not held to its old record.
        self.assertTrue(self.execute("complete", resume=True).success)
        self.assertTrue(paths.completion_start_path(STORE_ID, root=self.artifacts).is_file())
        self.prepare(*self.ALL)
        # The steps after Rho have not run yet: the run schedules them, and the staged Store is what Rho left.
        self.assertTrue(self.execute("completion-rho").success)
        self.prepare("completion-clump", "completion-overview", "completion-validate")

    def test_a_completion_scheduled_again_once_its_start_record_is_gone_is_refused(self) -> None:
        """As an input touched after Rho, or `complete` marked incomplete, schedules it again (#627 review)."""
        self.run_completion()
        start = paths.completion_start_path(STORE_ID, root=self.artifacts)
        self.assertFalse(start.exists())  # Rho, the first gated post step, removed it
        records = paths.records_dir(STORE_ID, root=self.artifacts)
        kept = {p: p.read_bytes() for p in records.glob("*.json")}
        complete = paths.record_path(STORE_ID, "complete", root=self.artifacts)
        for scheduled in (self.ALL, ("complete",)):
            with self.subTest(scheduled=scheduled):
                with self.assertRaisesRegex(ReleaseIdentityError, "would remove its record") as refused:
                    self.prepare(*scheduled)
                said = str(refused.exception)
                self.assertIn(str(complete), said)
                self.assertIn("Recovery is manual", said)
                self.assertNotIn("force", said.replace("--config", ""))
                self.assertEqual({p: p.read_bytes() for p in records.glob("*.json")}, kept)
                self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|rho|clump|overview")
        # So does a direct run's `onstart`, which shares the check.
        with self.assertRaisesRegex(ReleaseIdentityError, "would remove its record"):
            run.refuse_unevidenced_schedule([(self.artifacts, STORE_ID)], [(str(self.artifacts), STORE_ID, "complete")],
                                            release_run=None, handoff=None, registry_root=self.td / "stores")

    def test_a_kept_start_record_a_forced_run_and_a_failed_record_are_not_refused(self) -> None:
        self.run_completion()
        start = paths.completion_start_path(STORE_ID, root=self.artifacts)
        # A start record left holds the evidence: the retry judges the attempt by it, as before.
        start.write_text(json.dumps({"argv": []}))
        self.prepare(*self.ALL)
        start.unlink()
        # A forced run rebuilds the release, its start record discarded as before.
        run.prepare_release_run([(self.artifacts, STORE_ID)], forced={STORE_ID}, completing={STORE_ID},
                                registry_root=self.td / "stores",
                                rerun=[(str(self.artifacts), STORE_ID, record) for record in self.ALL])

    def test_a_producer_whose_record_says_it_failed_has_no_receipt_to_lose(self) -> None:
        self.run_completion()
        self.rewrite("complete", lambda r: r.update(success=False, exit_code=1))
        self.prepare(*self.ALL)


class TestOnstartSparesOnlyThePreflightedSchedule(CompletionSequence):
    """`onstart` skips its evidence check only for the schedule the entry point's preflight checked (#627 review).

    Snakemake plans its run again when it starts. The entry point hands its
    run the schedule its preflight checked (`run.preflighted_schedule`); any
    other schedule, or no hand-off, is checked as a direct run's is.
    """

    CLUMPS = True
    RHO = True
    STAMP = "20261220T000000Z"
    AGAIN = ("completion-clump", "completion-overview", "completion-validate")

    def records(self, names: tuple[str, ...]) -> list[tuple[str, str, str]]:
        return [(str(self.artifacts), STORE_ID, name) for name in names]

    def onstart(self, names: tuple[str, ...], *, handoff: str | None, release_run: str | None = STAMP) -> bool:
        return run.refuse_unevidenced_schedule(
            [(self.artifacts, STORE_ID)], self.records(names), release_run=release_run, handoff=handoff,
            registry_root=self.td / "stores")

    def preflighted(self, names: tuple[str, ...], stamp: str = STAMP) -> str:
        return run.preflighted_schedule(stamp, self.records(names))

    def test_the_schedule_the_preflight_checked_is_not_scanned_again(self) -> None:
        self.run_completion()
        with patch.object(release_identity, "require_sequence_evidence") as scan:
            self.assertFalse(self.onstart(("completion-validate",), handoff=self.preflighted(("completion-validate",))))
        scan.assert_not_called()

    def test_a_clump_added_after_the_preflight_is_refused_before_it_runs(self) -> None:
        self.run_completion()
        with self.assertRaisesRegex(ReleaseIdentityError, "not what step 'completion-rho', its last evidenced step"):
            self.onstart(self.AGAIN, handoff=self.preflighted(("completion-validate",)))
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|rho|clump|overview")

    def test_a_changed_schedule_the_evidence_still_allows_runs(self) -> None:
        self.run_completion()
        with patch.object(release_identity, "require_sequence_evidence",
                          wraps=release_identity.require_sequence_evidence) as scan:
            self.assertTrue(self.onstart(("completion-validate",), handoff=self.preflighted(())))
        scan.assert_called()

    def test_another_runs_hand_off_no_hand_off_and_a_direct_run_are_checked(self) -> None:
        self.run_completion()
        (self.partial() / "data.bin").write_text("built|completed|rho|clump|OVERVIEW")
        self.assertFalse(self.onstart(self.AGAIN, handoff=self.preflighted(self.AGAIN)))
        for handoff, release_run in ((self.preflighted(self.AGAIN, "20261219T000000Z"), self.STAMP),
                                     (None, self.STAMP), (self.preflighted(self.AGAIN), None)):
            with self.subTest(handoff=handoff, release_run=release_run), self.assertRaises(ReleaseIdentityError):
                self.onstart(self.AGAIN, handoff=handoff, release_run=release_run)
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|rho|clump|OVERVIEW")

    OTHER = "OGS-00043"

    def test_another_releases_changed_jobs_do_not_rescan_this_one(self) -> None:
        """An Observed-Only release whose Clumps an LD Store touch adds leaves the Hybrid's evidence unread."""
        self.run_completion()
        other = [(str(self.artifacts), self.OTHER, "overview")]
        planned = self.records(("completion-validate",)) + other
        handoff = run.preflighted_schedule(self.STAMP, planned)
        scheduled = [(self.artifacts, STORE_ID), (self.artifacts, self.OTHER)]
        actual = self.records(("completion-validate",)) + [(str(self.artifacts), self.OTHER, "clump"), *other]
        with patch.object(release_identity, "require_sequence_evidence") as scan, \
                patch.object(run, "refuse_unevidenced_outputs", wraps=run.refuse_unevidenced_outputs) as check:
            checked = run.refuse_unevidenced_schedule(scheduled, actual, release_run=self.STAMP, handoff=handoff,
                                                      registry_root=self.td / "stores")
        scan.assert_not_called()
        self.assertEqual(checked, [self.OTHER])
        ((checked_releases,), kwargs) = check.call_args
        self.assertEqual(checked_releases, [(self.artifacts, self.OTHER)])
        self.assertEqual(sorted(kwargs["rerun"]), sorted([(self.artifacts, self.OTHER, "clump"),
                                                          (self.artifacts, self.OTHER, "overview")]))

        # Should the Hybrid's own jobs change too, it is checked in full, and refused before Clumps runs again.
        actual = self.records(self.AGAIN) + [(str(self.artifacts), self.OTHER, "clump"), *other]
        with self.assertRaisesRegex(ReleaseIdentityError, "not what step 'completion-rho', its last evidenced step"):
            run.refuse_unevidenced_schedule(scheduled, actual, release_run=self.STAMP, handoff=handoff,
                                            registry_root=self.td / "stores")
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|rho|clump|overview")

    def test_a_schedule_too_long_to_hand_off_is_checked_again_in_full(self) -> None:
        many = [(str(self.artifacts), f"OGS-{n:05d}", "overview") for n in range(100, 1200)]
        self.assertIsNone(run.preflighted_schedule(self.STAMP, many))
        self.assertIsNotNone(run.preflighted_schedule(self.STAMP, many[:900]))
        self.run_completion()
        (self.partial() / "data.bin").write_text("built|completed|rho|clump|OVERVIEW")
        with self.assertRaises(ReleaseIdentityError):
            self.onstart(self.AGAIN, handoff=run.preflighted_schedule(self.STAMP, [*many, *self.records(self.AGAIN)]))

    def test_a_release_the_run_forces_is_not_held_to_what_it_replaces(self) -> None:
        self.run_completion()
        (self.partial() / "data.bin").write_text("built|completed|rho|clump|OVERVIEW")
        # Forced by this run: it holds the run's records snapshot (`run.forced_by_transaction`).
        paths.force_snapshot_path(STORE_ID, self.STAMP, root=self.artifacts).mkdir(parents=True)
        self.assertTrue(self.onstart(self.AGAIN, handoff=None))


class TestPreflightAndRecovery(CompletionSequence):
    """A staged completion is reused or published only while it is still the evidenced one."""

    def prepare(self, forced: frozenset[str] = frozenset()) -> None:
        run.prepare_release_run([(self.artifacts, STORE_ID)], forced=forced, completing={STORE_ID},
                                registry_root=self.td / "stores")

    def test_a_stale_staged_completion_is_refused_before_any_job_reuses_it(self) -> None:
        self.run_completion()
        (self.partial() / "data.bin").write_text("built|completed|OVERVIEW")
        with self.assertRaisesRegex(ReleaseIdentityError, "content") as refused:
            self.prepare()
        self.assertNotIn("force", str(refused.exception))
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|OVERVIEW")

    def test_a_successful_register_record_is_no_bypass(self) -> None:
        self.run_completion()
        write_register(self.artifacts, "completion-register", [
            paths.record_path(STORE_ID, s.name, root=self.artifacts) for s in self.steps()])
        (self.partial() / "data.bin").write_text("built|completed|OVERVIEW")
        with self.assertRaisesRegex(ReleaseIdentityError, "content"):
            self.prepare()

    def test_an_evidenced_staged_completion_and_a_forced_rebuild_pass(self) -> None:
        self.run_completion()
        self.prepare()
        (self.partial() / "data.bin").write_text("built|completed|OVERVIEW")
        self.prepare(forced=frozenset({STORE_ID}))

    def test_a_published_completion_has_nothing_staged_to_check(self) -> None:
        self.run_completion()
        self.register_completion()
        Engine.content_digest = False
        self.prepare()

    def test_an_observed_only_release_is_not_affected(self) -> None:
        Engine.content_digest = False
        other = write_bundle(self.td, completes=False, store_id="OGS-00043")
        write_records(other, self.artifacts, "build", producer=UNKNOWN)
        fake_store(paths.partial_store_path("OGS-00043", root=self.artifacts), "OGS-00043", "staged")
        run.prepare_release_run([(self.artifacts, "OGS-00043")], registry_root=self.td / "stores")

    def test_recovery_refuses_a_byte_substitution_and_keeps_the_marker(self) -> None:
        self.run_completion()
        with patch.object(register, "complete_publication", return_value=None):
            self.register_completion()
        (self.partial() / "data.bin").write_text("built|completed|OVERVIEW")
        with self.assertRaisesRegex(register.PublicationError, "not the Store the marker verified"):
            register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)
        self.assertEqual((self.live() / "data.bin").read_text(), "built")
        self.assertTrue(self.marker().is_file())

    def test_recovery_after_the_rename_refuses_a_byte_substitution_and_keeps_the_marker(self) -> None:
        self.run_completion()
        before = (self.b.root / "validation.yaml").read_bytes()
        with interrupt_at("store-published"), self.assertRaises(Interrupted):
            self.register_completion()
        self.assertEqual((self.live() / "data.bin").read_text(), "built|completed|overview")
        (self.live() / "data.bin").write_text("built|completed|OVERVIEW")  # the same size
        with self.assertRaisesRegex(register.PublicationError, "not the Store the marker verified"):
            register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)
        self.assertEqual((self.b.root / "validation.yaml").read_bytes(), before)
        self.assertTrue(self.marker().is_file())
        (self.live() / "data.bin").write_text("built|completed|overview")
        register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)  # the evidenced bytes again: recovered
        self.assertEqual(self.reload(self.b).validation["observed"]["release_id"], "OGS-00042-r2-completed")


class TestThePlanNamesEveryMaterialInput(Fixture):
    """The plan names a Hybrid completion's LD panel and a post step's LD Stores as inputs; scheduling is unchanged."""

    def test_a_hybrid_completion_reads_its_declared_panel(self) -> None:
        panel = self.td / "ld-panel"
        for declared in ({"--ld-panel": str(panel)}, {f"ld-panel={panel}": True}):
            with self.subTest(declared=declared):
                b = write_bundle(self.td, completes=True, layout="hybrid", complete_options={**declared, "ancestry": "EUR"})
                complete = step_of(b, self.artifacts, "complete")
                self.assertEqual(complete.inputs, [self.live(), panel])
                self.assertEqual(complete.reference_inputs, ())

    def test_a_hybrid_completion_without_a_panel_is_not_planned(self) -> None:
        b = write_bundle(self.td, completes=True, layout="hybrid", complete_options={"ancestry": "EUR"})
        with self.assertRaisesRegex(ValueError, "ld-panel"):
            plan(b, artifact_root=self.artifacts)

    def test_a_declared_exclusion_file_is_an_input(self) -> None:
        """`--not-imputed` (opengwasdb #579) names a file of Analyses left Observed-Only; it is optional."""
        panel, exclusions = self.td / "ld-panel", self.td / "not-imputed.json"
        b = write_bundle(self.td, completes=True, layout="hybrid",
                         complete_options={"ld-panel": str(panel), "not-imputed": str(exclusions)})
        self.assertEqual(step_of(b, self.artifacts, "complete").inputs, [self.live(), panel, exclusions])
        twice = write_bundle(self.td, completes=True, layout="hybrid", complete_options={
            "ld-panel": str(panel), "not-imputed": str(exclusions), f"not-imputed={exclusions}": True})
        with self.assertRaisesRegex(ValueError, "not-imputed"):
            plan(twice, artifact_root=self.artifacts)

    def test_a_two_id_completion_reads_its_declared_panel_and_exclusions(self) -> None:
        """A child completing another id's Store (`derived_from`) names the same inputs as one completing its own."""
        write_bundle(self.td, completes=False, layout="hybrid", store_id="OGS-00041")
        panel, exclusions = self.td / "ld-panel", self.td / "not-imputed.json"
        parent = paths.store_path("OGS-00041", root=self.artifacts)
        for options, inputs in (({"ld-panel": str(panel)}, [parent, panel]),
                                ({"ld-panel": str(panel), "not-imputed": str(exclusions)}, [parent, panel, exclusions])):
            with self.subTest(options=options):
                child = write_bundle(self.td, completes=True, layout="hybrid", derived_from="OGS-00041",
                                     complete_options={**options, "ancestry": "EUR"})
                [complete] = [s for s in plan(child, artifact_root=self.artifacts) if s.name == "complete"]
                self.assertEqual(complete.inputs, inputs)
                self.assertEqual(release_identity.release_id_args(complete.argv), [STORE_ID])
                [bound] = release_identity.bind_evidence([complete])
                self.assertEqual(bound.evidence_rule, RULE)
        without = write_bundle(self.td, completes=True, layout="hybrid", derived_from="OGS-00041",
                               complete_options={"ancestry": "EUR"})
        with self.assertRaisesRegex(ValueError, "ld-panel"):
            plan(without, artifact_root=self.artifacts)

    def test_post_steps_name_their_ld_stores_and_nothing_else_changes(self) -> None:
        ld_store = self.td / "ld" / "EUR.store"
        for layout, completes in (("hybrid", True), ("dense", True), ("dense", False)):
            with self.subTest(layout=layout, completes=completes):
                b = write_bundle(self.td, completes=completes, layout=layout,
                                 post={"clumps": True, "ld_stores": {"EUR": str(ld_store)}})
                steps = {s.name: s for s in plan(b, artifact_root=self.artifacts)}
                clump = steps.get("completion-clump") or steps["clump"]
                validate = steps.get("completion-validate") or steps["validate"]
                self.assertEqual((clump.inputs, validate.inputs), ([self.live(), ld_store], [self.live(), ld_store]))
                self.assertEqual((clump.reference_inputs, validate.reference_inputs), ((), ()))
                if completes and layout == "dense":
                    self.assertEqual(steps["complete"].inputs, [self.live()])


class TestEveryMaterialInputIsBound(CompletionSequence):
    """Neither the LD panel nor a post step's LD Store can be replaced at the same name."""

    CLUMPS = True

    def test_the_clump_records_its_ld_store(self) -> None:
        self.run_completion()
        self.assertEqual(self.record("completion-clump")["evidence"]["inputs"],
                         [{"path": str(self.ld_store), "digest": tree_digest(LD_STORE)}])

    def prepare(self) -> None:
        run.prepare_release_run([(self.artifacts, STORE_ID)], completing={STORE_ID}, registry_root=self.td / "stores")

    def test_changed_panel_bytes_at_the_same_path_are_refused(self) -> None:
        self.run_completion()
        (self.panel / "EUR" / "1" / "block.bin").write_bytes(b"panel-v2")
        self.assert_refused("step 'complete'.*inputs")
        with self.assertRaisesRegex(ReleaseIdentityError, "step 'complete'.*inputs"):
            self.prepare()

    def test_a_changed_exclusion_file_at_the_same_path_is_refused(self) -> None:
        exclusions = self.td / "not-imputed.json"
        exclusions.write_text('{"a1": "reason"}')
        self.b = write_bundle(
            self.td, completes=True, layout="hybrid", revision=2,
            build_options={"source-assembly": "hg38", "variant-reference": "/data/v.txt.gz"},
            complete_options={"ld-panel": str(self.panel), "not-imputed": str(exclusions), "ancestry": "EUR"},
            post={"clumps": True, "ld_stores": {"EUR": str(self.ld_store)}})
        self.run_completion()
        exclusions.write_text('{"a2": "reason"}')
        self.assert_refused("step 'complete'.*inputs")

    def test_changed_ld_store_bytes_at_the_same_path_are_refused(self) -> None:
        self.run_completion()
        (self.ld_store / "ld.bin").write_bytes(b"LD")
        self.assert_refused("step 'completion-clump'.*inputs")
        with self.assertRaisesRegex(ReleaseIdentityError, "step 'completion-clump'.*inputs"):
            self.prepare()

    def test_an_unchanged_sequence_passes_the_preflight(self) -> None:
        self.run_completion()
        self.prepare()

    def test_an_ld_store_changed_while_the_clump_ran_fails_it_and_keeps_the_store(self) -> None:
        self.execute("complete")
        self.assertFalse(self.execute("completion-clump", FAKE_TOUCH_INPUT="1").success)
        self.assertIn("changed while", self.record("completion-clump")["stderr"])
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed|clump")

    def test_a_missing_ld_store_never_runs_the_clump(self) -> None:
        self.execute("complete")
        shutil.rmtree(self.ld_store)
        with self.assertRaisesRegex(ReleaseIdentityError, "EUR.store"):
            self.execute("completion-clump")
        self.assertEqual((self.partial() / "data.bin").read_text(), "built|completed")
        self.assertFalse(paths.record_path(STORE_ID, "completion-clump", root=self.artifacts).exists())

    def test_a_missing_panel_never_starts_the_completion(self) -> None:
        fake_store(self.partial(), "OGS-00042-r2-completed", "older output")
        shutil.rmtree(self.panel)
        with self.assertRaisesRegex(ReleaseIdentityError, "ld-panel"):
            self.execute("complete")
        self.assertEqual((self.partial() / "data.bin").read_text(), "older output")
        self.assertFalse(paths.record_path(STORE_ID, "complete", root=self.artifacts).exists())


# -- a carried not-imputed table (#618) -------------------------------------------------


#: Why the owner left an Analysis uncompleted (14 Dec 2026): its `n` counts studies.
STUDY_COUNTS = "n column counts studies (fixture)"


def carry_not_imputed(b: bundle.Bundle, named: dict[str, str] | None = None, *, bind: Any = True,
                      table: bytes | None = None) -> bundle.Bundle:
    """`b` carrying `sidecars/not_imputed.json` as Manifest Generation writes it, bound in build.yaml (#618).

    `bind` True binds the table's checksum, False binds nothing, anything else is written as the binding.
    """
    data = bundle.render_not_imputed(named or {"a1": STUDY_COUNTS}) if table is None else table
    (b.root / "sidecars").mkdir(exist_ok=True)
    (b.root / bundle.NOT_IMPUTED_SIDECAR).write_bytes(data)
    build = yaml.safe_load((b.root / "build.yaml").read_text())
    if bind is True:
        build[bundle.NOT_IMPUTED_KEY] = {"sha256": hashlib.sha256(data).hexdigest()}
    elif bind is not False:
        build[bundle.NOT_IMPUTED_KEY] = bind
    (b.root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
    return bundle.load(b.store_id, registry_root=b.root.parent)


class TestACarriedNotImputedTable(Fixture):
    """A bundle's bound `sidecars/not_imputed.json` is a Hybrid completion's `--not-imputed`, staged under `work/`."""

    def staged(self, store_id: str = STORE_ID) -> Path:
        return paths.not_imputed_path(store_id, root=self.artifacts)

    def test_the_completion_reads_the_staged_table_and_the_build_phase_is_unchanged(self) -> None:
        panel = self.td / "ld-panel"
        options = {"ld-panel": str(panel), "ancestry": "EUR"}
        b = write_bundle(self.td, completes=True, layout="hybrid", complete_options=options)
        without = plan(b, artifact_root=self.artifacts)
        carried = carry_not_imputed(b)
        self.assertEqual([e for e in bundle.check(carried) if "not_imputed" in e], [])
        steps = plan(carried, artifact_root=self.artifacts)
        self.assertEqual([s for s in steps if s.phase == "build"], [s for s in without if s.phase == "build"])
        [complete] = [s for s in steps if s.name == "complete"]
        [before] = [s for s in without if s.name == "complete"]
        self.assertEqual(self.staged(), self.artifacts / STORE_ID / "work" / "not_imputed.json")
        self.assertEqual(complete.argv, [*before.argv, "--not-imputed", str(self.staged())])
        self.assertEqual(complete.inputs, [self.live(), panel, self.staged()])
        self.assertEqual(complete.reference_inputs, ())
        self.assertEqual(release_identity.bind_evidence([complete])[0].evidence_rule, RULE)
        self.assertEqual([s for s in steps if s.name != "complete"], [s for s in without if s.name != "complete"])

    def test_an_observed_only_release_carries_it_for_a_later_completion_and_plans_as_before(self) -> None:
        b = write_bundle(self.td, completes=False, layout="hybrid")
        without = plan(b, artifact_root=self.artifacts)
        self.assertEqual(plan(carry_not_imputed(b), artifact_root=self.artifacts), without)

    def test_a_two_id_child_reads_its_own_staged_table(self) -> None:
        write_bundle(self.td, completes=False, layout="hybrid", store_id="OGS-00041")
        panel = self.td / "ld-panel"
        child = carry_not_imputed(write_bundle(self.td, completes=True, layout="hybrid", derived_from="OGS-00041",
                                               complete_options={"ld-panel": str(panel), "ancestry": "EUR"}))
        [complete] = [s for s in plan(child, artifact_root=self.artifacts) if s.name == "complete"]
        self.assertEqual(complete.argv[-2:], ["--not-imputed", str(self.staged())])
        self.assertEqual(complete.inputs, [paths.store_path("OGS-00041", root=self.artifacts), panel, self.staged()])

    def test_a_table_and_its_binding_must_agree(self) -> None:
        for name, carry, refusal in (
            ("binding, no table", lambda b: self.drop_table(carry_not_imputed(b)), "does not carry"),
            ("table, no binding", lambda b: carry_not_imputed(b, bind=False), "does not bind"),
            ("malformed binding", lambda b: carry_not_imputed(b, bind={"sha256": "ABC"}), "64 lower-case hex"),
            ("linked table", lambda b: self.link_table(b), "resolves outside the bundle|must be a regular file"),
        ):
            for completes in (True, False):
                with self.subTest(name, completes=completes):
                    b = carry(write_bundle(self.td, completes=completes, layout="hybrid",
                                           complete_options={"ld-panel": "/data/ld", "ancestry": "EUR"}))
                    self.assertTrue(any(re.search(refusal, error) for error in bundle.check(b)), bundle.check(b))
                    if completes:
                        with self.assertRaisesRegex(ValueError, refusal):
                            plan(b, artifact_root=self.artifacts)
                    shutil.rmtree(self.td / "stores" / STORE_ID)

    def test_a_changed_table_fails_the_bundle_check(self) -> None:
        b = write_bundle(self.td, completes=True, layout="hybrid")
        bound = hashlib.sha256(bundle.render_not_imputed({"a1": STUDY_COUNTS})).hexdigest()
        for table, refusal in ((b'{"a1": "edited"}\n', "but build.yaml binds"),
                               (b'{"a2": "not built"}\n', "does not build"),
                               (b'{"a1": " "}\n', "no reason")):
            with self.subTest(table=table):
                binding = {"sha256": hashlib.sha256(table).hexdigest()} if refusal != "but build.yaml binds" else {
                    "sha256": bound}
                errors = bundle.check(carry_not_imputed(b, table=table, bind=binding))
                self.assertTrue(any(refusal in error for error in errors), errors)

    def test_a_carried_table_is_not_also_a_recipe_option(self) -> None:
        b = carry_not_imputed(write_bundle(self.td, completes=True, layout="hybrid", complete_options={
            "ld-panel": "/data/ld", "ancestry": "EUR", "not-imputed": "/data/elsewhere.json"}))
        with self.assertRaisesRegex(ValueError, "not-imputed.*sidecars/not_imputed.json"):
            plan(b, artifact_root=self.artifacts)

    def test_only_a_completion_that_takes_it_may_carry_one(self) -> None:
        b = carry_not_imputed(write_bundle(self.td, completes=True, layout="dense"))
        with self.assertRaisesRegex(ValueError, "complete-dense.*takes no --not-imputed"):
            plan(b, artifact_root=self.artifacts)

    def test_a_column_exclusion_alone_names_nothing(self) -> None:
        """A sample-size-column exclusion never routes an Analysis to Observed-Only (#618)."""
        b = write_bundle(self.td, completes=True, layout="hybrid")
        header, row = b.analyses_path.read_text().splitlines()
        b.analyses_path.write_text(f"{header}\tsample_size_column_exclusion_reason\n{row}\tn holds fractions\n")
        [complete] = [s for s in plan(self.reload(b), artifact_root=self.artifacts) if s.name == "complete"]
        self.assertNotIn("--not-imputed", complete.argv)

    def test_staging_copies_only_the_bound_bytes_afresh_for_the_step_that_reads_them(self) -> None:
        b = carry_not_imputed(write_bundle(self.td, completes=True, layout="hybrid"))
        carried = (b.root / bundle.NOT_IMPUTED_SIDECAR).read_bytes()
        self.assertIsNone(resources.stage_not_imputed_for_step(b, self.artifacts, [self.live()]))
        self.assertFalse(self.staged().exists())
        self.assertEqual(resources.stage_not_imputed_for_step(b, self.artifacts, [self.staged()]), self.staged())
        self.assertEqual(self.staged().read_bytes(), carried)
        # A copy left by an earlier attempt, or changed since, is replaced by the bound bytes.
        self.staged().write_text('{"a9": "stale"}\n')
        resources.stage_not_imputed_for_step(b, self.artifacts, [self.staged()])
        self.assertEqual(self.staged().read_bytes(), carried)
        # A table edited after generation is not the bound one: refused, and the staged copy is untouched.
        (b.root / bundle.NOT_IMPUTED_SIDECAR).write_text('{"a1": "edited after generation"}\n')
        with self.assertRaisesRegex(resources.ReferenceResourceError, "not the table build.yaml binds"):
            resources.stage_not_imputed_for_step(b, self.artifacts, [self.staged()])
        self.assertEqual(self.staged().read_bytes(), carried)
        (b.root / bundle.NOT_IMPUTED_SIDECAR).unlink()
        with self.assertRaisesRegex(resources.ReferenceResourceError, "does not carry"):
            resources.stage_not_imputed_for_step(self.reload(b), self.artifacts, [self.staged()])
        unbound = write_bundle(self.td, completes=True, layout="hybrid")
        with self.assertRaisesRegex(resources.ReferenceResourceError, "carries no"):
            resources.stage_not_imputed(unbound, self.staged())

    def drop_table(self, b: bundle.Bundle) -> bundle.Bundle:
        (b.root / bundle.NOT_IMPUTED_SIDECAR).unlink()
        return self.reload(b)

    def link_table(self, b: bundle.Bundle) -> bundle.Bundle:
        carried = carry_not_imputed(b)
        outside = self.td / "outside.json"
        shutil.move(b.root / bundle.NOT_IMPUTED_SIDECAR, outside)
        (b.root / bundle.NOT_IMPUTED_SIDECAR).symlink_to(outside)
        return self.reload(carried)


class TestACarriedNotImputedTableIsBound(CompletionSequence):
    """The staged table a Hybrid completion reads is bound by its evidence; a changed copy is refused (#618)."""

    def setUp(self) -> None:
        super().setUp()
        self.b = carry_not_imputed(self.b)
        resources.stage_not_imputed(self.b, paths.not_imputed_path(STORE_ID, root=self.artifacts))

    def test_the_completion_records_the_staged_table_and_a_changed_copy_is_refused(self) -> None:
        staged = paths.not_imputed_path(STORE_ID, root=self.artifacts)
        self.run_completion()
        complete = self.record("complete")
        self.assertEqual(complete["argv"][-2:], ["--not-imputed", str(staged)])
        recorded = {item["path"]: item["digest"] for item in complete["evidence"]["inputs"]}
        self.assertEqual(recorded[str(staged)]["sha256"], hashlib.sha256(staged.read_bytes()).hexdigest())
        self.register_completion()

    def test_a_staged_copy_changed_after_the_completion_is_refused(self) -> None:
        self.run_completion()
        paths.not_imputed_path(STORE_ID, root=self.artifacts).write_text('{"a1": "another reason"}\n')
        self.assert_refused("step 'complete'.*inputs")

    def regenerate(self) -> None:
        """A regenerated declaration, internally consistent: the bundle's table and its binding both change."""
        self.b = carry_not_imputed(self.b, {"a1": "another reason"})

    def preflight(self) -> None:
        run.refuse_unevidenced_schedule([(self.artifacts, STORE_ID)], [], release_run=None, handoff=None,
                                        registry_root=self.td / "stores")

    def test_a_regenerated_declaration_does_not_register_the_older_result(self) -> None:
        """The staged copy still holds the decisions the producer used, and so does its evidence (#618)."""
        self.run_completion()
        staged = paths.not_imputed_path(STORE_ID, root=self.artifacts)
        before = staged.read_bytes()
        self.regenerate()
        self.assertEqual(staged.read_bytes(), before)
        self.assert_refused("not_imputed.json.*build.yaml binds")
        with self.assertRaisesRegex(ValueError, "not_imputed.json.*build.yaml binds"):
            self.preflight()

    def test_a_declaration_removed_after_the_completion_does_not_register_it(self) -> None:
        self.run_completion()
        build = yaml.safe_load((self.b.root / "build.yaml").read_text())
        del build[bundle.NOT_IMPUTED_KEY]
        (self.b.root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
        (self.b.root / bundle.NOT_IMPUTED_SIDECAR).unlink()
        self.b = bundle.load(STORE_ID, registry_root=self.td / "stores")
        # The plan no longer passes --not-imputed, so register's argv check refuses it first.
        self.assert_refused("argv drifted")
        # Preflight: the plan has no --not-imputed now, so the producer's argv is not the plan's.
        with self.assertRaisesRegex(ValueError, "another argv than the plan's"):
            self.preflight()

    def test_a_missing_sidecar_after_the_completion_is_refused_before_anything_is_reused(self) -> None:
        self.run_completion()
        (self.b.root / bundle.NOT_IMPUTED_SIDECAR).unlink()
        self.b = bundle.load(STORE_ID, registry_root=self.td / "stores")
        for refused in (self.register_completion, self.preflight):
            with self.assertRaisesRegex(ValueError, "which the bundle does not carry"):
                refused()
        self.assertTrue(self.partial().is_dir())
        self.assertFalse(self.marker().exists())

    def test_an_unchanged_declaration_still_registers_after_a_preflight(self) -> None:
        self.run_completion()
        self.preflight()
        with patch.object(register, "complete_publication", return_value=None):
            self.register_completion()

    def test_an_interrupted_completion_does_not_resume_on_another_declaration(self) -> None:
        """Restaged from the regenerated binding, as the step rule stages it, the input differs from the start."""
        self.assertFalse(self.execute("complete", FAKE_INTERRUPT="complete-hybrid").success)
        self.regenerate()
        resources.stage_not_imputed(self.b, paths.not_imputed_path(STORE_ID, root=self.artifacts))
        with self.assertRaisesRegex((run.ResumeRefusedError, ReleaseIdentityError), "not the content it started from"):
            self.execute("complete")
        self.assertTrue(paths.completion_checkpoint_path(STORE_ID, root=self.artifacts).is_dir())


class TestAnExplicitNotImputedFileAtTheStagedPath(CompletionSequence):
    """A recipe's own `complete.options.not-imputed` at `work/not_imputed.json` is its input, not a carried table (#618).

    The bundle declares no table, so nothing stages over the file, and preflight
    and register hold it as any other input: by the producer's evidence.
    """

    TABLE = b'{"a1": "explicit"}\n'

    def setUp(self) -> None:
        super().setUp()
        self.staged = paths.not_imputed_path(STORE_ID, root=self.artifacts)
        self.staged.parent.mkdir(parents=True, exist_ok=True)
        self.staged.write_bytes(self.TABLE)
        build = yaml.safe_load((self.b.root / "build.yaml").read_text())
        build["complete"]["options"]["not-imputed"] = str(self.staged)
        (self.b.root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
        self.b = bundle.load(STORE_ID, registry_root=self.td / "stores")

    def test_it_is_not_staged_over_and_the_completion_registers_with_it(self) -> None:
        complete = next(step for step in self.steps() if step.name == "complete")
        self.assertIsNone(resources.stage_not_imputed_for_step(self.b, self.artifacts, complete.inputs))
        self.run_completion()
        record = self.record("complete")
        self.assertEqual(record["argv"][record["argv"].index("--not-imputed") + 1], str(self.staged))
        recorded = {item["path"]: item["digest"] for item in record["evidence"]["inputs"]}
        self.assertEqual(recorded[str(self.staged)]["sha256"], hashlib.sha256(self.TABLE).hexdigest())
        self.assertEqual(self.staged.read_bytes(), self.TABLE)
        run.refuse_unevidenced_schedule([(self.artifacts, STORE_ID)], [], release_run=None, handoff=None,
                                        registry_root=self.td / "stores")
        with patch.object(register, "complete_publication", return_value=None):
            self.register_completion()

    def test_a_changed_explicit_file_is_refused_as_any_input_is(self) -> None:
        self.run_completion()
        self.staged.write_bytes(b'{"a1": "changed"}\n')
        self.assert_refused("step 'complete'.*inputs")


# -- Dense resume: same argv is not same data -------------------------------------------


class TestDenseResumeChecksTheContentItCanRead(Fixture):
    """An interrupted `complete-dense` resumes on the input content it started from, as far as it can be read.

    An engine without the content digest records a Store input as unread,
    and the Dense flow resumes as it did; any other input is read from its
    own bytes. With the digest, a changed Store input refuses.
    """

    def setUp(self) -> None:
        super().setUp()
        self.b = write_bundle(self.td, completes=True, revision=2)
        self.source = fake_store(self.live(), "OGS-00042-r2", "built")
        self.step = step_of(self.b, self.artifacts, "complete")
        paths.completion_checkpoint_path(STORE_ID, root=self.artifacts).mkdir(parents=True)

    def start(self, **started: Any) -> None:
        run.write_record_atomically(
            {"planned_argv": list(self.step.argv), "checkpoint": "x", "opengwasdb_rev": CURRENT, **started},
            paths.completion_start_path(STORE_ID, root=self.artifacts))

    def resume(self) -> list[str]:
        with patch.object(engine, "executable_commit", return_value=CURRENT), \
                patch.object(run, "get_opengwasdb_executable", return_value="/fake/bin/opengwasdb"):
            return run.resume_argv_for_completion(self.step, list(self.step.argv), STORE_ID, self.artifacts)

    def test_with_the_digest_unchanged_inputs_resume_and_changed_ones_refuse(self) -> None:
        Engine.content_digest = True
        self.start(inputs=release_identity.input_evidence(self.step.inputs, strict=False))
        self.assertEqual(self.resume()[1], "complete-dense-resume")
        (self.source / "data.bin").write_text("BUILT")
        with self.assertRaisesRegex(run.ResumeRefusedError, "not the content it started from") as refused:
            self.resume()
        self.assertNotIn("force", str(refused.exception))
        self.assertTrue(paths.completion_checkpoint_path(STORE_ID, root=self.artifacts).is_dir())

    def test_an_engine_without_the_digest_still_resumes_a_dense_completion(self) -> None:
        Engine.content_digest = False
        started = release_identity.input_evidence(self.step.inputs, strict=False)
        self.assertEqual(started, [{"path": str(self.live()), "digest": None}])
        self.start(inputs=started)
        self.assertEqual(self.resume()[1], "complete-dense-resume")

    def test_a_start_record_from_before_627_resumes_as_before(self) -> None:
        self.start()
        self.assertEqual(self.resume()[1], "complete-dense-resume")

    def test_a_store_input_read_at_start_must_still_be_read(self) -> None:
        Engine.content_digest = True
        self.start(inputs=release_identity.input_evidence(self.step.inputs, strict=False))
        Engine.content_digest = False
        with self.assertRaisesRegex(run.ResumeRefusedError, "not the content it started from"):
            self.resume()


class TestInputDigests(Fixture):
    """A non-Store input is read from its own bytes, all of them, or refused; a Store's digest has the engine's form."""

    def test_a_file_is_named_by_its_bytes_not_its_name_or_time(self) -> None:
        reference = self.td / "panel.txt"
        reference.write_text("abc")
        before = release_identity.input_evidence([reference])
        os.utime(reference, (0, 0))
        self.assertEqual(release_identity.input_evidence([reference]), before)
        reference.write_text("abd")
        self.assertNotEqual(release_identity.input_evidence([reference]), before)

    def test_a_directory_names_every_path_and_byte_unambiguously(self) -> None:
        digests = set()
        for layout in ({"a": "bc"}, {"ab": "c"}, {"a\nb": ""}, {"a": "", "b": ""}, {"sub/a": "bc"}):
            directory = self.td / f"layout-{len(digests)}"
            for name, text in layout.items():
                (directory / name).parent.mkdir(parents=True, exist_ok=True)
                (directory / name).write_text(text)
            digests.add(release_identity.content_digest(directory))
        self.assertEqual(len(digests), 5)

    def test_links_special_files_and_unreadable_directories_are_refused(self) -> None:
        cases = {"symbolic link": lambda d: (d / "link").symlink_to(self.td),
                 "neither a regular file": lambda d: os.mkfifo(d / "fifo")}
        if os.geteuid() != 0:
            cases["cannot be read"] = lambda d: ((d / "closed").mkdir(), (d / "closed").chmod(0))
        for what, make in cases.items():
            with self.subTest(what=what):
                directory = self.td / what.replace(" ", "-")
                directory.mkdir()
                make(directory)
                try:
                    with self.assertRaisesRegex(ReleaseIdentityError, what):
                        release_identity.content_digest(directory)
                finally:
                    if (directory / "closed").exists():
                        (directory / "closed").chmod(0o700)

    def test_a_store_digest_not_in_the_engines_form_is_refused(self) -> None:
        store = fake_store(self.td / "s.opengwasdb", "OGS-00042", "x")
        Engine.content_digest = True
        self.assertEqual(release_identity.store_digest(store), sha("x"))
        for algorithm, digest in (("ogstores-content-sha256-v1", "a" * 64), (CONTRACT_ALGORITHM, "A" * 64),
                                  (CONTRACT_ALGORITHM, "a" * 63)):
            with self.subTest(algorithm=algorithm, digest=digest):
                answer = json.dumps({"content_digest": {"algorithm": algorithm, "sha256": digest}})
                with patch.object(store_info_module, "_default_runner",
                                  lambda argv: subprocess.CompletedProcess(argv, 0, answer, "")):
                    with self.assertRaisesRegex(ReleaseIdentityError, "content digest"):
                        release_identity.store_digest(store)


# -- the pinned lookup, from the Analysis Catalog ----------------------------------------


class TestAPinnedReadHoldsItsRelease(Fixture):
    """A pinned read holds its Store still, with the Store's own release lock, until the reader is done (#627).

    The lock is the one every run, publication, Increment, rewrite and
    recovery of that Store takes exclusively (`paths.release_lock_path`); the
    reader takes it shared and never waits. These are real `flock`s on
    temporary roots: a lock held elsewhere refuses the read, the read refuses
    a publisher until it ends, no other Store is held, and an early failure
    lets the Store go. A Store moved meanwhile by a route that takes no lock
    is refused at the end of the read. A Snakemake register job takes the
    same lock exclusively when run directly, and rests on the entry point's
    lock under the entry point, never taking it twice.
    """

    def setUp(self) -> None:
        super().setUp()
        self.b = write_bundle(self.td, completes=False)
        registered(self.b, observed={"release_id": "OGS-00042"})
        fake_store(self.live(), "OGS-00042", "served")

    def locks(self) -> Any:
        locks = release.ReleaseLocks(self.artifacts)
        self.addCleanup(locks.release_all)
        return locks

    def test_the_read_holds_its_store_until_it_ends(self) -> None:
        with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts) as store:
            self.assertEqual((store / "data.bin").read_text(), "served")
            with self.assertRaisesRegex(release.ReleaseInProgressError, "in progress"):
                self.locks().acquire(STORE_ID)
            # Readers share it; another Store is not held.
            with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
                pass
            other = self.locks()
            other.acquire("OGS-00043")
            other.release("OGS-00043")
        self.locks().acquire(STORE_ID)

    def test_a_run_holding_the_store_refuses_the_read(self) -> None:
        holder = self.locks()
        holder.acquire(STORE_ID)
        with self.assertRaisesRegex(ReleaseIdentityError, "holds its lock.*Nothing was read"):
            with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
                self.fail("read while a run held the Store")
        holder.release(STORE_ID)
        self.assertEqual(pinned_path(self.reload(self.b), "OGS-00042", self.artifacts), self.live())

    def test_a_run_in_another_process_refuses_the_read_and_is_refused_by_it(self) -> None:
        held = self.td / "held"
        script = (
            "import sys, time\nfrom pathlib import Path\nfrom ogstores import release\n"
            "locks = release.ReleaseLocks(Path(sys.argv[1])); locks.acquire(sys.argv[2])\n"
            "Path(sys.argv[3]).write_text('held')\ntime.sleep(30)\n"
        )
        holder = subprocess.Popen([sys.executable, "-c", script, str(self.artifacts), STORE_ID, str(held)])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        for _ in range(200):
            if held.exists():
                break
            holder.poll()
            self.assertIsNone(holder.returncode)
            time.sleep(0.05)
        with self.assertRaisesRegex(ReleaseIdentityError, f"pid {holder.pid}"):
            with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
                pass
        holder.kill()
        holder.wait()
        with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
            probe = subprocess.run([sys.executable, "-c", script, str(self.artifacts), STORE_ID, str(held) + "2"],
                                   capture_output=True, text=True, timeout=60)
        self.assertNotEqual(probe.returncode, 0)
        self.assertIn("in progress", probe.stderr)

    def test_an_early_failure_lets_the_store_go(self) -> None:
        with self.assertRaisesRegex(ReleaseIdentityError, "does not resolve"):
            with release_identity.read_pinned(self.reload(self.b), "OGS-00042-r9", self.artifacts):
                self.fail("an unresolved pin was read")
        locks = self.locks()
        locks.acquire(STORE_ID)
        locks.release_all()
        with self.assertRaisesRegex(RuntimeError, "the reader failed"):
            with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
                raise RuntimeError("the reader failed")
        locks = self.locks()
        locks.acquire(STORE_ID)

    def test_a_publication_in_flight_refuses_the_read(self) -> None:
        for leftover in (self.marker(), paths.backup_store_path(STORE_ID, root=self.artifacts)):
            with self.subTest(leftover=leftover.name):
                if leftover.suffix == ".json":
                    leftover.write_text("{}")
                else:
                    fake_store(leftover, "OGS-00042", "old")
                with self.assertRaisesRegex(ReleaseIdentityError, "is pending"):
                    with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
                        self.fail("read during a publication")
                shutil.rmtree(leftover) if leftover.is_dir() else leftover.unlink()

    def test_a_direct_registration_takes_the_lock_readers_share(self) -> None:
        """A register job outside the entry point holds the Store's lock exclusively while it publishes (#627)."""
        with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
            with self.assertRaisesRegex(release.ReleaseInProgressError, "in progress"):
                with release.held_for_registration(STORE_ID, self.artifacts, None):
                    self.fail("registered while a reader held the Store")
        with release.held_for_registration(STORE_ID, self.artifacts, None):
            with self.assertRaisesRegex(ReleaseIdentityError, "holds its lock.*Nothing was read"):
                with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
                    self.fail("read while a registration held the Store")
            other = self.locks()
            other.acquire("OGS-00043")
        # Released when the job ends, failed or not.
        with self.assertRaisesRegex(RuntimeError, "register failed"):
            with release.held_for_registration(STORE_ID, self.artifacts, None):
                raise RuntimeError("register failed")
        self.assertEqual(pinned_path(self.reload(self.b), "OGS-00042", self.artifacts), self.live())

    def test_under_the_entry_point_registration_rests_on_its_runs_lock(self) -> None:
        """The entry point holds the lock for its Snakemake jobs; a job taking it again would refuse itself (#627)."""
        stamp = "20261220T000000Z"
        with self.assertRaisesRegex(register.RegisterError, f"run {stamp}.*holds no lock.*Nothing was registered"):
            with release.held_for_registration(STORE_ID, self.artifacts, stamp):
                self.fail("registered under a run that holds no lock")
        entry_point = self.locks()
        entry_point.acquire(STORE_ID)
        with release.held_for_registration(STORE_ID, self.artifacts, stamp):
            with self.assertRaisesRegex(ReleaseIdentityError, "holds its lock"):
                with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts):
                    pass
        self.assertTrue(entry_point.holds(STORE_ID))
        self.assertIsNotNone(release.lock_holder(STORE_ID, self.artifacts))

    def test_a_store_moved_by_a_route_without_the_lock_is_refused_when_the_read_ends(self) -> None:
        with self.assertRaisesRegex(ReleaseIdentityError, "moved while it was read"):
            with release_identity.read_pinned(self.reload(self.b), "OGS-00042", self.artifacts) as store:
                # A route that takes no lock: the old release is set aside, another takes its path.
                store.rename(store.with_name("elsewhere"))
                fake_store(self.live(), "OGS-00042-r2", "successor")
        self.assertEqual((self.live() / "data.bin").read_text(), "successor")


class TestPinnedLookupFromTheCatalog(Fixture):
    """A reader pins the catalogue's `(store_id, release_id)` and reads that release or nothing."""

    def catalog_pin(self) -> str:
        """Build the catalogue for the registry as it stands, and read the Store's pinned release from it."""
        catalog_root = self.td / "catalog-root"
        ensure_licence_tables(self.td / "stores")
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
        self.assertEqual(pinned_path(b, new_pin, self.artifacts), self.live())
        self.assertEqual(pinned_path(b, old_pin, self.artifacts), old / "store.opengwasdb")

    def test_a_retry_that_has_not_published_leaves_the_pin_on_the_live_release(self) -> None:
        b = self.served("OGS-00042")
        fake_store(self.live(), "OGS-00042", "old")
        fake_store(self.partial(), "OGS-00042-r2", "staged")
        self.assertEqual(pinned_path(b, self.catalog_pin(), self.artifacts), self.live())
        with self.assertRaisesRegex(ReleaseIdentityError, "does not resolve"):
            pinned_path(b, "OGS-00042-r2", self.artifacts)

    def test_an_in_place_addition_keeps_its_pin_on_the_live_state(self) -> None:
        earlier = archive(self.artifacts, "20261216T000000Z", served_record("OGS-00042"),
                          store=("OGS-00042", "before-addition"))
        b = self.served("OGS-00042", post_additions=[{"release_id": "OGS-00042", "replaced_archive": str(earlier)}])
        fake_store(self.live(), "OGS-00042", "after-addition")
        self.assertEqual(pinned_path(b, self.catalog_pin(), self.artifacts), self.live())

    def test_an_archived_addition_resolves_to_its_later_state(self) -> None:
        earlier = archive(self.artifacts, "20261216T000000Z", served_record("OGS-00042"),
                          store=("OGS-00042", "before-addition"))
        later = archive(self.artifacts, "20261217T000000Z", served_record(
            "OGS-00042", post_additions=[{"release_id": "OGS-00042", "replaced_archive": str(earlier)}]),
            store=("OGS-00042", "after-addition"))
        b = self.served("OGS-00042-r2")
        fake_store(self.live(), "OGS-00042-r2", "new")
        self.assertEqual(pinned_path(b, "OGS-00042", self.artifacts), later / "store.opengwasdb")

    def test_two_unrelated_stores_reporting_one_pin_refuse(self) -> None:
        for stamp in ("20261216T000000Z", "20261217T000000Z"):
            archive(self.artifacts, stamp, served_record("OGS-00042"), store=("OGS-00042", stamp))
        b = self.served("OGS-00042-r2")
        fake_store(self.live(), "OGS-00042-r2", "new")
        with self.assertRaisesRegex(ReleaseIdentityError, "ambiguous"):
            pinned_path(b, "OGS-00042", self.artifacts)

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
