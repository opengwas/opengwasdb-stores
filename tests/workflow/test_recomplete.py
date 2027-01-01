#!/usr/bin/env python3
"""Completing a published release again from its own observed associations (ADR 0037, amendment for stores#665).

No engine is needed: `opengwasdb` is a stub on PATH, installed at the commit
`pixi.lock` names, that answers for the commands this route runs. It is the
release-identity suite's fake engine with `extract-observed` and a Dense
completion added. What extraction and completion put in a Store is the
engine's to test (`tests/test_extract_observed.py` there).

Each release starts published, build phase and completion, against one LD
panel; its recipe then names another and `release_revision: 2`. Held here:

1. A Dense and a Hybrid release are each extracted, checked, completed and
   published under the new ids; the live Store is untouched until the swap and
   archived by it. Afterwards the recipe has nothing left to do, for this
   command, the amendment check and a real Snakemake dry run.
2. A failed step leaves the published release byte-identical, and the same
   command resumes: the extraction and the finished blocks are not done again.
   A build from source continues from its checkpoint, whether it failed or was killed.
3. Another plan is refused while an attempt is open; `--start-afresh` discards it,
   and nothing else deletes what it saved.
4. Every release the route cannot stand for is refused before anything is
   written.
5. A publication that fails after the Store was staged puts everything back.

Run from the repository root:
    pixi run -e dev test --suite workflow/recomplete
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

import release_identity_fixtures as identity

from ogstores import (
    amendment,
    bundle,
    engine,
    manifest,
    paths,
    recomplete,
    register,
    release,
    release_identity,
    resources,
    run,
)
from ogstores.plan import plan

REPO_ROOT = Path(__file__).resolve().parents[2]
STORE_ID = identity.STORE_ID
OLD, NEW = f"{STORE_ID}-completed", f"{STORE_ID}-r2-completed"

#: The commands the shared fake engine has not got, run before it; every call is logged.
EXTRA_COMMANDS = '''\
import json, os, shutil, sys
from pathlib import Path
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
command, args = (sys.argv[1] if len(sys.argv) > 1 else "--help"), sys.argv[2:]
if command == os.environ.get("FAKE_MISSING"):
    sys.exit(f"No such command {command!r}")
def store(path, store_id, release, data, **info):
    path.mkdir(parents=True)
    (path / "info.json").write_text(json.dumps(
        {"store_id": store_id, "release_id": release, "format_version": "0.4.0", **info}))
    (path / "data.bin").write_text(data)
if "--help" not in args and command == "extract-observed":
    source, dest, release = Path(args[0]), Path(args[1]), args[args.index("--release-id") + 1]
    if dest.exists():
        sys.exit(f"error: {dest} already exists")
    was = json.loads((source / "info.json").read_text())
    data = (source / "data.bin").read_text().split("|")[0]
    if os.environ.get("FAKE_FAIL") == command:
        dest.mkdir()
        sys.exit("fake engine: extraction failed")
    store(dest, was["store_id"], release, data, completion_state="observed_only")
    if (source / "dense").is_dir():
        store(dest / "dense", was["store_id"] + "-dense", release, data)
    print(json.dumps({"n_variants": 10, "n_analyses": 1}))
    sys.exit(0)
if "--help" not in args and command in ("complete-dense", "complete-dense-resume"):
    if command == "complete-dense":
        parent, dest, release = Path(args[0]), Path(args[1]), args[args.index("--release-id") + 1]
        checkpoint = dest.parent / f".{dest.name}.checkpoint"
        checkpoint.mkdir(parents=True)
        (checkpoint / "build_params.json").write_text(json.dumps(
            {"source": str(parent), "dest": str(dest), "release": release}))
    else:
        checkpoint = Path(args[0])
        params = json.loads((checkpoint / "build_params.json").read_text())
        parent, dest, release = Path(params["source"]), Path(params["dest"]), params["release"]
    if os.environ.get("FAKE_INTERRUPT") == command:
        sys.exit("fake engine: interrupted")
    store(dest, "OGS-00042", release, (parent / "data.bin").read_text() + "|completed",
          completion_state="reference_completed")
    shutil.rmtree(checkpoint)
    print(json.dumps({"n_variants": 10, "n_analyses": 1, "format_version": "0.4.0"}))
    sys.exit(0)
if "--help" in args:
    sys.exit(0)
if command == "build-hybrid":
    dest, release = Path(args[1]), args[args.index("--release-id") + 1]
    if os.environ.get("FAKE_FAIL") == command:
        sys.exit("fake engine: build failed")
    assert Path(args[0]).is_file(), "the build reads its manifest"
    # As opengwasdb: a build that fails keeps the release it was writing in its checkpoint, and one
    # killed leaves it beside the destination, where no resume looks.
    checkpoint, work = dest.parent / f".{dest.name}.checkpoint", dest.parent / f".{dest.name}.tmp.{os.getpid()}"
    now = {"argv": [a for a in args if a != "--resume"], "manifest_mtime_ns": Path(args[0]).stat().st_mtime_ns}
    if "--resume" in args:
        if json.loads((checkpoint / "build_params.json").read_text()) != now:
            sys.exit("fake engine: a parameter or input changed")
        if not (checkpoint / "staged" / "dense").is_dir():
            sys.exit("fake engine: the checkpoint holds no staged release to resume")
        (checkpoint / "staged").rename(work)
    elif "--checkpoint" in args:
        if checkpoint.exists():
            sys.exit("fake engine: a checkpoint is in the way")
        (work / "dense").mkdir(parents=True)
        checkpoint.mkdir()
        (checkpoint / "build_params.json").write_text(json.dumps(now))
        (checkpoint / "spill").write_text("hours of reading")
    stop = os.environ.get("FAKE_STOP_BUILD")
    if stop == "failed":
        work.rename(checkpoint / "staged")
    if stop in ("failed", "killed"):
        sys.exit(f"fake engine: {stop}")
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(checkpoint, ignore_errors=True)
    store(dest, "OGS-00042", release, "observed", completion_state="observed_only")
    store(dest / "dense", "OGS-00042-dense", release, "observed")
    if stop == "unrecorded":
        sys.exit("fake engine: stopped once its Store was in place")
    print(json.dumps({"n_variants": 10, "n_analyses": 1, "format_version": "0.4.0"}))
    sys.exit(0)
'''


def tree(root: Path) -> dict[str, tuple[int, bytes]]:
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes())
            for p in sorted(root.rglob("*")) if p.is_file()}


class RecompleteCase(unittest.TestCase):
    LAYOUT = "dense"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(tmp.cleanup)
        self.td = Path(tmp.name)
        self.registry, self.artifacts = self.td / "stores", self.td / "artifacts"
        self.live = paths.store_path(STORE_ID, root=self.artifacts)
        self.private = paths.recompletion_root(STORE_ID, root=self.artifacts)
        self.records = paths.records_dir(STORE_ID, root=self.artifacts)
        self.panels = {name: identity.write_tree(self.td / name, identity.PANEL) for name in ("old-panel", "new-panel")}
        self.ld_stores = {name: identity.write_tree(self.td / name, {"ld": b"1"}) for name in ("old-ld", "new-ld")}
        self.references = {
            "byte-genome": str(identity.write_tree(self.td / "refs", {"grch38.bytes": b"ACGT"}) / "grch38.bytes"),
            "dbsnp": str(identity.write_tree(self.td / "refs" / "dbsnp", {"table": b"rs1"}))}
        self._engine()
        self._published()
        self.b = self.recipe("new-panel", revision=2)

    def _engine(self) -> None:
        prefix = self.td / "engine"
        dist = prefix / "opengwasdb-0.0.0.dist-info"
        dist.mkdir(parents=True)
        (dist / "METADATA").write_text("Name: opengwasdb\nVersion: 0.0.0\n")
        (dist / "direct_url.json").write_text(json.dumps({
            "url": "https://github.com/opengwas/opengwasdb",
            "vcs_info": {"vcs": "git", "commit_id": engine.locked_commit(REPO_ROOT / "pixi.lock")}}))
        (prefix / "bin").mkdir()
        fake = prefix / "bin" / "opengwasdb"
        fake.write_text(f"#!{sys.executable}\n{EXTRA_COMMANDS}\n{identity.FAKE_ENGINE}", encoding="utf-8")
        fake.chmod(0o755)
        self.log = self.td / "calls.jsonl"
        (self.td / "snakemake").mkdir()
        env = {release.SNAKEMAKE_DIRECTORY_ENV: str(self.td / "snakemake"),
               "PATH": f"{prefix / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_LOG": str(self.log),
               "PYTHONNOUSERSITE": "1"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def recipe(self, panel: str, *, revision: int | None, ld_store: str | None = None,
               **build_options: Any) -> bundle.Bundle:
        return identity.write_bundle(
            self.td, completes=True, layout=self.LAYOUT, revision=revision,
            build_options={**self.references, **build_options},
            complete_options={"ld-panel": str(self.panels[panel]), "ancestry": "EUR", **self.references},
            post={"clumps": True, "ld_stores": {"EUR": str(self.ld_stores[ld_store])}} if ld_store else None)

    def _published(self, ld_store: str | None = None) -> None:
        b = self.recipe("old-panel", revision=None, ld_store=ld_store)
        manifest_p = paths.build_manifest_path(STORE_ID, root=self.artifacts)
        manifest_p.parent.mkdir(parents=True, exist_ok=True)
        manifest.materialise_build_manifest(b.root / "analyses.tsv", manifest_p,
                                            paths.build_manifest_sidecar_path(STORE_ID, root=self.artifacts))
        identity.fake_store(self.live, OLD, "observed|completed", dense=OLD if self.LAYOUT == "hybrid" else None,
                            format_version="0.4.0", completion_state="reference_completed")
        identity.registered(b, observed={"release_id": OLD, "completion_state": "reference_completed"})
        for phase, step in (("build", "register"), ("completion", "completion-register")):
            identity.write_records(b, self.artifacts, phase)
            identity.write_register(self.artifacts, step, [
                paths.record_path(STORE_ID, s.name, root=self.artifacts)
                for s in plan(b, artifact_root=self.artifacts) if s.phase == phase])

    # -- running it

    def go(self, *, env: dict[str, str] | None = None, **options: Any) -> dict[str, Any] | None:
        with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                return recomplete.recomplete(
                    STORE_ID, registry_root=self.registry, artifact_root=self.artifacts, **options)
            finally:
                self.out = out.getvalue()

    def calls(self) -> list[str]:
        """The Store-writing commands the engine ran, in order."""
        if not self.log.exists():
            return []
        lines = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [argv[0] for argv in lines if argv[0] not in ("info", "--help", "--version") and "--help" not in argv]

    def published(self) -> dict[str, Any]:
        store_dir = paths.store_dir(STORE_ID, root=self.artifacts)
        return {"store": tree(self.live), "records": tree(self.records),
                "validation": (self.b.root / "validation.yaml").read_bytes(),
                "beside": sorted(p.name for p in store_dir.iterdir() if p.name not in ("work", "tmp"))}

    def snakemake(self, *options: str) -> str:
        """A Snakemake run of the release in the checkout's own working directory, with its default triggers."""
        ran = subprocess.run(
            [sys.executable, "-m", "snakemake", "--snakefile", str(REPO_ROOT / "workflow" / "Snakefile"), *options,
             "--config", f"registry_root={self.registry}", f"artifact_root={self.artifacts}", "--", STORE_ID],
            cwd=self.td / "snakemake", capture_output=True, text=True, timeout=600)
        return ran.stdout + ran.stderr

    def info(self, store: Path) -> dict[str, Any]:
        return json.loads((store / "info.json").read_text(encoding="utf-8"))

    def record(self, name: str) -> dict[str, Any]:
        record = run.read_record(paths.record_path(STORE_ID, name, root=self.artifacts))
        assert record is not None
        return record

    def kill_at(self, boundary: str, **options: bool) -> None:
        """A run killed as SIGKILL would leave it, at `boundary` (`run.fault_boundary`)."""
        code = (f"from ogstores.recomplete import recomplete; recomplete({STORE_ID!r}, "
                f"registry_root={str(self.registry)!r}, artifact_root={str(self.artifacts)!r}, **{options!r})")
        killed = subprocess.run([sys.executable, "-c", code], env={**os.environ, run.KILL_AT_ENV: boundary},
                                capture_output=True, text=True, timeout=600)
        self.assertEqual(killed.returncode, 137, killed.stderr[-2000:])

    def assert_refused(self, *phrases: str, written: bool = False, **options: Any) -> None:
        before = self.published()
        with self.assertRaises(recomplete.RecompletionRefused) as raised:
            self.go(**options)
        for phrase in phrases:
            self.assertIn(phrase, str(raised.exception))
        self.assertEqual(self.published(), before)
        if not written:
            self.assertEqual(self.calls(), [])
            self.assertFalse(self.private.exists())


class DenseTest(RecompleteCase):

    def test_a_release_is_completed_again_and_replaces_the_old_one(self) -> None:
        self.assertNotEqual(amendment.published_store_changes(self.b, self.artifacts), [],
                            "the recipe must plan another completion than the published one")
        old = tree(self.live)

        validation = self.go()

        assert validation is not None
        self.assertEqual(self.info(self.live)["release_id"], NEW)
        self.assertEqual((self.live / "data.bin").read_text(), "observed|completed|overview")
        self.assertEqual(self.calls()[:3], ["extract-observed", "check-observed-view", f"complete-{self.LAYOUT}"])
        self.assertEqual(self.calls().count("check-observed-view"), 2)
        on_disk = yaml.safe_load((self.b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["observed"]["release_id"], NEW)
        self.assertEqual(on_disk["observed"]["completion_state"], "reference_completed")
        self.assertEqual(on_disk[recomplete.BLOCK], {
            "source_release_id": OLD, "observed_release_id": f"{STORE_ID}-r2", "build_release_id": STORE_ID})
        # The replaced Store and its records are the rollback.
        archive = Path(validation["replaced"]["archive"])
        self.assertEqual({k: v[1] for k, v in tree(archive / "store.opengwasdb").items()},
                         {k: v[1] for k, v in old.items()})
        self.assertFalse(self.private.exists())
        # The completion's record names the new panel; the build's is the one the data came from.
        self.assertIn(str(self.panels["new-panel"]), self.record("complete")["planned_argv"])
        self.assertIn(STORE_ID, self.record("build")["planned_argv"])
        self.assertEqual(self.record(run.EXTRACT_OBSERVED_STEP)["planned_argv"][2], str(self.live))

    def test_the_recipe_then_has_nothing_left_to_do(self) -> None:
        self.go()
        b = bundle.load(STORE_ID, registry_root=self.registry)

        self.assertEqual(amendment.published_store_changes(b, self.artifacts), [])
        before, calls = self.published(), self.calls()
        self.assertIsNone(self.go())
        self.assertIn("nothing to do", self.out)
        self.assertEqual((self.published(), self.calls()), (before, calls))
        # The tolerance is for the recorded pair alone: another build is still a change.
        changed = self.recipe("new-panel", revision=2, **{"chunk-size": "7"})
        self.assertNotEqual(amendment.published_store_changes(changed, self.artifacts), [])
        self.assertNotEqual(amendment.published_store_changes(self.recipe("new-panel", revision=3), self.artifacts), [])

    def test_snakemake_schedules_nothing_afterwards_though_it_ran_the_first_completion(self) -> None:
        """Its metadata holds the replaced Clumps' LD Store as an input, which its `input` trigger compares."""
        self._published(ld_store="old-ld")
        aside = self.live.rename(self.td / "aside")  # a published release's jobs are refused, `--touch` too
        self.snakemake("--cores", "1", "--touch", "--forceall")
        aside.rename(self.live)
        self.assertIn("Nothing to be done", self.snakemake("--dry-run"))
        self.recipe("new-panel", revision=2, ld_store="new-ld")
        self.assertNotIn("Nothing to be done", self.snakemake("--dry-run"))

        self.go()

        self.assertIn("Nothing to be done", self.snakemake("--dry-run"))

    def test_a_recipe_changed_again_under_the_same_revision_is_refused(self) -> None:
        """Never "nothing to do": the published release is not the one the recipe now plans."""
        self.go()
        (self.live / "info.json").write_text(json.dumps(  # what the fake Hybrid completion leaves out
            {**self.info(self.live), "format_version": "0.4.0", "completion_state": "reference_completed"}))
        self.b = self.recipe("old-panel", revision=2)
        calls = self.calls()

        for options in ({}, {"dry_run": True}):
            with self.assertRaisesRegex(recomplete.RecompletionRefused, "release_revision: 3"):
                self.go(**options)

        self.assertEqual(self.calls(), calls)

    def test_the_live_store_serves_until_the_swap_and_a_stopped_completion_resumes(self) -> None:
        before = self.published()
        complete = f"complete-{self.LAYOUT}"
        with self.assertRaises(run.StepExecutionError):
            self.go(env={"FAKE_INTERRUPT": complete})
        self.assertEqual(self.published(), before)

        self.go()

        self.assertEqual(self.info(self.live)["release_id"], NEW)
        self.assertEqual([c for c in self.calls() if c.startswith(("extract", "complete"))],
                         ["extract-observed", complete, f"{complete}-resume"])

    def test_a_failed_later_step_keeps_the_completion(self) -> None:
        before = self.published()
        with self.assertRaises(run.StepExecutionError):
            self.go(env={"FAKE_FAIL": "validate"})
        self.assertEqual(self.published(), before)

        self.go()

        self.assertEqual(self.calls().count(f"complete-{self.LAYOUT}"), 1)
        self.assertEqual(self.calls().count("regenerate-overview"), 1)

    def test_a_step_stopped_while_writing_the_store_starts_again_from_the_store_it_received(self) -> None:
        """Clumps, Rho and the subsets write the completed Store in place, so half of one must not be built on."""
        real, stopped = run.execute_step, []

        def stop(step: Any, *args: Any, **kwargs: Any) -> Any:
            if "overview" in step.name and not stopped:
                stopped.append(step.name)
                with open(paths.partial_store_path(STORE_ID, root=self.private) / "data.bin", "a") as handle:
                    handle.write("|half")
                raise KeyboardInterrupt
            return real(step, *args, **kwargs)

        with mock.patch.object(run, "execute_step", side_effect=stop):
            with self.assertRaises(KeyboardInterrupt):
                self.go()
        self.assertEqual(len(stopped), 1)

        self.go()

        self.assertEqual((self.live / "data.bin").read_text(), "observed|completed|overview")
        self.assertEqual(self.calls().count(f"complete-{self.LAYOUT}"), 1, "the completion is not done again")
        self.assertFalse(self.private.exists())

    def test_a_failed_extraction_is_done_again_whole(self) -> None:
        with self.assertRaises(run.StepExecutionError):
            self.go(env={"FAKE_FAIL": "extract-observed"})

        self.go()

        self.assertEqual(self.calls().count("extract-observed"), 2)
        self.assertEqual(self.info(self.live)["release_id"], NEW)

    def test_an_extraction_that_fails_its_check_is_never_completed(self) -> None:
        before = self.published()
        with self.assertRaises(run.StepExecutionError):
            self.go(env={"FAKE_FAIL": "check-observed-view"})
        self.assertEqual(self.published(), before)
        self.assertFalse(paths.store_path(STORE_ID, root=self.private).exists())
        self.assertNotIn(f"complete-{self.LAYOUT}", self.calls())

    def test_an_open_attempt_is_held_to_its_plan(self) -> None:
        with self.assertRaises(run.StepExecutionError):
            self.go(env={"FAKE_INTERRUPT": f"complete-{self.LAYOUT}"})
        self.b = self.recipe("old-panel", revision=2)
        self.assert_refused("another steps", "--start-afresh", written=True)

        self.go(start_afresh=True)

        self.assertIn(str(self.panels["old-panel"]), self.record("complete")["planned_argv"])
        self.assertEqual(self.calls().count("extract-observed"), 2)

    def test_a_failed_publication_puts_everything_back_and_can_be_retried(self) -> None:
        before = self.published()
        with mock.patch.object(recomplete.staged_publication, "republication",
                               side_effect=register.RegisterError("no record")):
            with self.assertRaisesRegex(recomplete.RecompletionRefused, "no record"):
                self.go()
        self.assertEqual({**self.published(), "records": None}, {**before, "records": None})
        self.assertEqual({k: v[1] for k, v in self.published()["records"].items()},
                         {k: v[1] for k, v in before["records"].items()})
        self.assertTrue(paths.partial_store_path(STORE_ID, root=self.private).is_dir())
        calls = self.calls()

        self.go()

        self.assertEqual(self.calls(), calls, "the finished steps are not run again")
        self.assertEqual(self.info(self.live)["release_id"], NEW)

    def test_a_run_killed_while_staging_names_its_remedy_and_then_finishes(self) -> None:
        self.kill_at(recomplete.BOUNDARIES[1])
        partial = paths.partial_store_path(STORE_ID, root=self.artifacts)
        kept = paths.partial_store_path(STORE_ID, root=self.private)
        self.assertEqual(self.info(self.live)["release_id"], OLD)
        with self.assertRaises(recomplete.RecompletionRefused) as raised:
            self.go()
        for phrase in ("--resolve-snapshot restore", f"{partial}: move it back to {kept}"):
            self.assertIn(phrase, str(raised.exception))
        calls = self.calls()

        (snapshot,) = run.pending_force_snapshots(STORE_ID, self.artifacts)
        run.restore_force_snapshot(snapshot)
        partial.rename(kept)
        self.go()

        self.assertEqual(self.calls(), calls)
        self.assertEqual(self.info(self.live)["release_id"], NEW)

    def test_a_run_killed_after_the_swap_is_finished_by_its_operator(self) -> None:
        self.kill_at("store-published")
        with self.assertRaisesRegex(recomplete.RecompletionRefused, "--recover-publication"):
            self.go()

        register.complete_publication(STORE_ID, self.artifacts, by=register.BY_OPERATOR)
        self.assertIsNone(self.go())

        self.assertEqual(self.info(self.live)["release_id"], NEW)
        self.assertFalse(self.private.exists(), "the extracted copy is removed once nothing is left to do")

    def test_a_dry_run_writes_nothing(self) -> None:
        before = self.published()
        self.assertIsNone(self.go(dry_run=True))
        for name in ("extract-observed", "extraction-check", "complete", "completion-register"):
            self.assertIn(f"  {name}", self.out)
        self.assertEqual(self.published(), before)
        self.assertFalse(self.private.exists())
        self.assertEqual(self.calls(), [])


class RefusalTest(RecompleteCase):
    """Each is refused before anything is written."""

    def test_no_new_release_revision(self) -> None:
        self.b = self.recipe("new-panel", revision=None)
        self.assert_refused("already served", "release_revision: 2")

    def test_a_recipe_that_changes_the_observed_data(self) -> None:
        self.b = self.recipe("new-panel", revision=2, **{"chunk-size": "7"})
        self.assert_refused("no longer describes the observed data", "force=1")

    def test_a_release_never_completed(self) -> None:
        paths.record_path(STORE_ID, "completion-register", root=self.artifacts).unlink()
        self.assert_refused("published no completion", f"pixi run release {STORE_ID}")

    def test_a_release_changed_since_its_completion(self) -> None:
        register_p = paths.record_path(STORE_ID, "completion-register", root=self.artifacts)
        for block in recomplete.UNSUPPORTED_BLOCKS:
            with self.subTest(block):
                record = json.loads(register_p.read_text(encoding="utf-8"))
                run.write_record_atomically({**record, block: {"x": 1}}, register_p)
                self.assert_refused(block)
                run.write_record_atomically(record, register_p)

    def test_a_live_store_that_is_not_the_registered_release(self) -> None:
        info = {**self.info(self.live), "release_id": "OGS-00042-other"}
        (self.live / "info.json").write_text(json.dumps(info))
        self.assert_refused("OGS-00042-other")

    def test_an_engine_without_the_command(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_MISSING": "extract-observed"}):
            self.assert_refused("does not provide extract-observed")

    def test_a_ragged_release(self) -> None:
        document = yaml.safe_load((self.b.root / "build.yaml").read_text(encoding="utf-8"))
        document["layout"] = "ragged"
        (self.b.root / "build.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
        self.assert_refused("Ragged")

    def test_a_leftover_snapshot(self) -> None:
        paths.partial_store_path(STORE_ID, root=self.artifacts).mkdir()
        self.assert_refused(".partial")


class FromSourceTest(RecompleteCase):
    """The observed data built again from the study files, in the private root (opengwas/opengwasdb#367)."""

    LAYOUT = "hybrid"

    def go(self, **options: Any) -> dict[str, Any] | None:
        return super().go(from_source=True, **options)

    def test_a_held_rebuild_is_published_by_the_same_command_with_new_records_for_both_phases(self) -> None:
        self.b = self.recipe("new-panel", revision=2, **{"chunk-size": "7"})  # another build, which extraction refuses
        old_admission = paths.admission_record_path(STORE_ID, root=self.artifacts)
        identity.write_tree(old_admission, {"counts": b"old"})
        before = self.published()

        self.assertIsNone(self.go(hold=True))

        self.assertEqual(self.published(), before)
        self.assertIn("held at", self.out)
        self.assertNotIn("extract-observed", self.calls())
        self.assertEqual(self.calls()[0], "build-hybrid")
        identity.write_tree(paths.admission_record_path(STORE_ID, root=self.private), {"counts": b"new"})
        calls = self.calls()

        validation = self.go()

        assert validation is not None
        self.assertEqual(self.calls(), calls, "the finished steps are not run again")
        self.assertEqual(self.info(self.live)["release_id"], NEW)
        self.assertIn(f"{STORE_ID}-r2", self.record("build")["planned_argv"])
        self.assertIn("--chunk-size", self.record("build")["planned_argv"])
        self.assertIsNone(self.record("register")["published_store"])
        self.assertEqual(validation[recomplete.BLOCK], {
            "source_release_id": OLD, "observed_release_id": f"{STORE_ID}-r2",
            "build_release_id": f"{STORE_ID}-r2", amendment.REBUILT_FROM_SOURCE: True})
        archive = Path(validation["replaced"]["archive"])
        self.assertEqual((old_admission / "counts").read_bytes(), b"new")
        self.assertEqual((archive / old_admission.name / "counts").read_bytes(), b"old")
        self.assertIn(STORE_ID, json.loads((archive / "records" / "build.json").read_text())["planned_argv"])
        self.assertFalse(self.private.exists())
        # The recipe then has nothing left to do, and another build is still a change.
        b = bundle.load(STORE_ID, registry_root=self.registry)
        self.assertEqual(amendment.published_store_changes(b, self.artifacts), [])
        self.assertIsNone(self.go())
        self.assertIn("nothing to do", self.out)
        self.assertNotEqual(
            amendment.published_store_changes(self.recipe("new-panel", revision=2), self.artifacts), [])

    def test_a_build_that_saved_nothing_starts_again_and_a_stopped_completion_resumes(self) -> None:
        before = self.published()
        with self.assertRaises(run.StepExecutionError):
            super().go(from_source=True, env={"FAKE_FAIL": "build-hybrid"})
        with self.assertRaises(run.StepExecutionError):
            super().go(from_source=True, env={"FAKE_INTERRUPT": "complete-hybrid"})
        self.assertEqual(self.published(), before)

        self.go()

        self.assertEqual([c for c in self.calls() if c.startswith(("build", "complete"))],
                         ["build-hybrid", "build-hybrid", "complete-hybrid", "complete-hybrid-resume"])

    def test_the_operators_recovery_after_the_swap_puts_the_build_files_in_place(self) -> None:
        live = paths.admission_record_path(STORE_ID, root=self.artifacts)
        identity.write_tree(live, {"counts": b"old"})
        self.go(hold=True)
        identity.write_tree(paths.admission_record_path(STORE_ID, root=self.private), {"counts": b"new"})
        manifest_p = paths.build_manifest_path(STORE_ID, root=self.artifacts)
        manifest_p.write_text("the replaced release's\n", encoding="utf-8")
        built = paths.build_manifest_path(STORE_ID, root=self.private).read_bytes()
        self.kill_at("store-published", from_source=True)
        with self.assertRaisesRegex(recomplete.RecompletionRefused, "--recover-publication"):
            self.go()

        route = release.Invocation(config={
            "registry_root": str(self.registry), "artifact_root": str(self.artifacts)})
        release.recover_publication(route, STORE_ID, self.artifacts)

        self.assertEqual(self.info(self.live)["release_id"], NEW)
        self.assertEqual((live / "counts").read_bytes(), b"new")
        self.assertEqual(manifest_p.read_bytes(), built)
        (archive,) = paths.replaced_dir(STORE_ID, "x", root=self.artifacts).parent.iterdir()
        self.assertEqual((archive / live.name / "counts").read_bytes(), b"old")
        self.assertIsNone(self.go())
        self.assertFalse(self.private.exists())

    def test_another_publication_leaves_a_held_rebuild_s_files_alone(self) -> None:
        self.go()
        live = paths.admission_record_path(STORE_ID, root=self.artifacts)
        identity.write_tree(live, {"counts": b"r2"})
        manifest_p = paths.build_manifest_path(STORE_ID, root=self.artifacts)
        built = manifest_p.read_bytes()
        info = {**self.info(self.live), "format_version": "0.4.0", "completion_state": "reference_completed"}
        (self.live / "info.json").write_text(json.dumps(info))  # which the fake engine leaves out
        self.b = self.recipe("new-panel", revision=3)
        rows = self.b.root / "analyses.tsv"
        rows.write_text(rows.read_text(encoding="utf-8").replace("/x/a1.vcf.gz", "/x/r3.vcf.gz"), encoding="utf-8")
        self.go(hold=True)
        fresh = identity.write_tree(paths.admission_record_path(STORE_ID, root=self.private), {"counts": b"r3"})
        self.assertNotEqual(paths.build_manifest_path(STORE_ID, root=self.private).read_bytes(), built)

        # As the finish of a Clumps addition to r2 asks, whose record carries r2's `recompletion` block.
        release.settle_rebuilt_files(STORE_ID, self.artifacts, self.td / "archive", NEW)

        self.assertEqual((live / "counts").read_bytes(), b"r2")
        self.assertEqual(manifest_p.read_bytes(), built)
        self.assertEqual((fresh / "counts").read_bytes(), b"r3")
        self.go()
        self.assertEqual((live / "counts").read_bytes(), b"r3")

    def test_rows_changed_under_a_published_revision_or_with_none_are_refused(self) -> None:
        self.b = self.recipe("new-panel", revision=None)
        self.assert_refused("declares no `release_revision`")
        self.b = self.recipe("new-panel", revision=2)
        self.go()
        rows = self.b.root / "analyses.tsv"
        rows.write_text(rows.read_text(encoding="utf-8").replace("/x/a1.vcf.gz", "/x/other.vcf.gz"), encoding="utf-8")
        self.assert_refused("has changed since", written=True)

    def test_a_correction_after_a_rebuild_is_placed_by_the_increments_the_rebuild_holds(self) -> None:
        published = [mock.Mock(status=status, number=n, document={"published": {"release_id": f"r-{n}"}}, adds_rows=False)
                     for n, status in ((1, "published"), (2, "published"), (3, "open"))]
        with mock.patch.object(recomplete.increment, "load", return_value=published):
            validation = self.go()
        assert validation is not None
        self.assertEqual(validation[recomplete.BLOCK][amendment.REBUILT_RELEASES], {NEW: 2})
        entry = {**self.corrected("sd", release_id="after", replaced=NEW)}
        for kept, placed in ((validation, [2]), ({}, None)):
            later = replace(self.b, validation={**kept, bundle.EFFECT_SCALE_HISTORY: [entry]})
            if placed is None:
                with self.assertRaisesRegex(recomplete.increment.IncrementError, "is unknown"):
                    recomplete.increment.correction_placements(later, published)
            else:
                _, found = recomplete.increment.correction_placements(later, published)
                self.assertEqual([count for _, count in found], placed)

    def test_a_held_rebuild_of_other_rows_or_corrections_is_not_published(self) -> None:
        self.go(hold=True)
        rows = self.b.root / "analyses.tsv"
        text = rows.read_text(encoding="utf-8")
        self.assertEqual(text.count("/x/a1.vcf.gz"), 1)
        rows.write_text(text.replace("/x/a1.vcf.gz", "/x/repaired.vcf.gz"), encoding="utf-8")
        self.assert_refused("built from other rows", written=True)
        rows.write_text(text, encoding="utf-8")
        (self.b.root / "corrections").mkdir()
        built_in = self.b.root / recomplete.BUILT_IN_CORRECTION
        built_in.write_text(json.dumps(self.corrected("sd")), encoding="utf-8")
        self.assert_refused("another effect_scale_corrections", written=True)
        built_in.unlink()
        self.assertIsNotNone(self.go())

    def test_snakemake_schedules_nothing_afterwards_though_it_ran_the_first_build(self) -> None:
        aside = self.live.rename(self.td / "aside")
        self.snakemake("--cores", "1", "--touch", "--forceall")
        aside.rename(self.live)
        self.assertIn("Nothing to be done", self.snakemake("--dry-run"))

        self.go()

        self.assertIn("Nothing to be done", self.snakemake("--dry-run"))

    def corrected(self, to: str, *, release_id: str = "", replaced: str = OLD) -> dict[str, Any]:
        """An `effect_scale_corrections` entry that gave a1 the stored scale `to`, from the bundle's table."""
        table = self.b.root / "corrections" / "table.tsv"
        table.parent.mkdir(exist_ok=True)
        table.write_text("analysis_id\nbasis\na1\tundo_sd\n", encoding="utf-8")
        return {"release_id": release_id, "replaced_release_id": replaced, "erratum": "a1 is corrected.",
                "table": {"path": "corrections/table.tsv", "sha256": resources.sha256_file(table)},
                "rescaled": [{"analysis_id": "a1", "basis": "undo_sd", "factor": 2.0,
                              "to": {"stored_effect_scale": to}}]}

    def test_a_release_changed_since_its_completion_keeps_its_corrections_and_gains_the_one_built_in(self) -> None:
        register_p = paths.record_path(STORE_ID, "completion-register", root=self.artifacts)
        record = json.loads(register_p.read_text(encoding="utf-8"))
        run.write_record_atomically({**record, "correction": {"x": 1}}, register_p)
        earlier = self.corrected("sd", release_id=OLD, replaced="OGS-00042-before")
        observed = {"release_id": OLD, "completion_state": "reference_completed"}
        identity.registered(self.b, observed=observed, effect_scale_corrections=[
            {**earlier, "rescaled": [{**earlier["rescaled"][0], "to": {"stored_effect_scale": "log_or"}}]}])
        self.assert_refused("would undo effect-scale corrections", "a1's row has stored_effect_scale='sd'")
        identity.registered(self.b, observed=observed, effect_scale_corrections=[earlier])
        built_in = self.b.root / recomplete.BUILT_IN_CORRECTION
        entry = self.corrected("sd")
        for wrong, phrase in (
            ({"replaced_release_id": "OGS-00042-other"}, "not the live"),
            ({"table": {**entry["table"], "sha256": "0" * 64}}, "not the file it records"),
            ({"release_id": NEW}, "names a release_id"),
            ({"rescaled": []}, "rescales nothing"),
            ({"rescaled": [{**entry["rescaled"][0], "to": {"stored_effect_scale": "log_or"}}]}, "would undo"),
        ):
            with self.subTest(phrase):
                built_in.write_text(json.dumps({**entry, **wrong}), encoding="utf-8")
                self.assert_refused(phrase)
        built_in.write_text(json.dumps(entry), encoding="utf-8")

        validation = self.go()

        assert validation is not None
        written = yaml.safe_load((self.b.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(written["effect_scale_corrections"], [earlier, {**entry, "release_id": NEW}])
        self.assertNotIn("correction", self.record("completion-register"))
        self.assertIsNone(self.go())
        self.assertIn("nothing to do", self.out)
        # The next release carries both, and does not add the built-in one again.
        self.b = self.recipe("new-panel", revision=3)
        info = {**self.info(self.live), "format_version": "0.4.0", "completion_state": "reference_completed"}
        (self.live / "info.json").write_text(json.dumps(info))  # which the fake engine leaves out
        validation = self.go()
        assert validation is not None
        self.assertEqual(len(validation["effect_scale_corrections"]), 2)

    def test_a_built_in_correction_and_a_rewritten_release_are_refused(self) -> None:
        built_in = self.b.root / recomplete.BUILT_IN_CORRECTION
        entry = self.corrected("sd")
        built_in.write_text(json.dumps(entry), encoding="utf-8")
        with self.assertRaisesRegex(recomplete.RecompletionRefused, "needs --from-source"):
            super().go()
        built_in.unlink()
        register_p = paths.record_path(STORE_ID, "completion-register", root=self.artifacts)
        record = json.loads(register_p.read_text(encoding="utf-8"))
        run.write_record_atomically({**record, "rewrite": {"x": 1}}, register_p)
        self.assert_refused("rewrite")

    def test_an_attempt_from_the_live_store_is_not_continued_from_source(self) -> None:
        with self.assertRaises(run.StepExecutionError):
            super().go(env={"FAKE_INTERRUPT": "complete-hybrid"})
        self.assert_refused("another steps", written=True)


class StoppedBuildTest(RecompleteCase):
    """A build from source stopped part-way, over what it saved (opengwas/opengwasdb#367)."""

    LAYOUT = "hybrid"

    def recipe(self, *args: Any, **options: Any) -> bundle.Bundle:
        """The shared recipe over a study file that exists."""
        self.source = self.td / "a1.vcf.gz"
        if not self.source.exists():
            self.source.write_bytes(b"study")
        rows = super().recipe(*args, **options).analyses_path
        rows.write_text(rows.read_text(encoding="utf-8").replace("/x/a1.vcf.gz", str(self.source)), encoding="utf-8")
        return bundle.load(STORE_ID, registry_root=self.registry)

    def go(self, **options: Any) -> dict[str, Any] | None:
        return super().go(from_source=True, **options)

    def stop_build(self, how: str) -> dict[str, tuple[int, bytes]]:
        """A run whose build stops `how` the fake engine is told, and what it leaves in the private root."""
        calls = len(self.calls())
        with self.assertRaises(run.StepExecutionError):
            self.go(env={"FAKE_STOP_BUILD": how})
        self.assertEqual(len(self.calls()), calls + 1)
        return tree(self.private)

    def test_a_stopped_build_continues_from_its_checkpoint(self) -> None:
        self.b = self.recipe("new-panel", revision=2, checkpoint=True)
        before = self.published()
        checkpoint = paths.completion_checkpoint_path(STORE_ID, root=self.private)
        saved = str((checkpoint / "spill").relative_to(self.private))
        killed = self.stop_build("killed")
        self.assertIn(saved, killed)
        self.assertFalse((checkpoint / "staged").exists(), "a killed build leaves its release outside")

        self.go(dry_run=True)
        self.assertIn(f"build (continues from {checkpoint})", self.out)
        self.assertEqual(tree(self.private), killed, "a dry run moves nothing")

        for how in ("failed", "killed"):
            self.assertEqual(self.stop_build(how)[saved], killed[saved], how)
            self.assertIn("continuing", self.out)
        self.assertEqual(self.published(), before)
        self.go()

        ran = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        builds = [argv for argv in ran if argv[0] == "build-hybrid" and "--help" not in argv]
        self.assertEqual(["--resume" in argv for argv in builds], [False, True, True, True])
        self.assertEqual(self.info(self.live)["release_id"], NEW)
        self.assertEqual(self.record("build")["argv"][-1], "--resume")
        self.assertNotIn("--resume", self.record("build")["planned_argv"])
        self.assertIsNone(self.go())
        self.assertIn("nothing to do", self.out)

    def test_what_a_stopped_build_saved_is_deleted_only_when_asked(self) -> None:
        self.b = self.recipe("new-panel", revision=2, checkpoint=True)
        killed = self.stop_build("killed")
        beside = paths.partial_store_path(STORE_ID, root=self.private).parent

        def refused(*phrases: str) -> None:
            held = tree(self.private)
            self.assert_refused(*phrases, written=True)
            self.assertEqual(tree(self.private), held)

        self.b = self.recipe("old-panel", revision=2, checkpoint=True)
        refused("another steps")
        self.b = self.recipe("new-panel", revision=2, checkpoint=True)
        another = replace(engine.identify(), commit="f" * 40)
        with mock.patch.object(engine, "identify", return_value=another), \
                mock.patch.object(recomplete.runtime, "verify_runtime_for_releases"), \
                mock.patch.object(release_identity, "require_reviewed_producer"):
            refused("another opengwasdb_rev")
        second = beside / ".store.opengwasdb.partial.tmp.second"
        (second / "dense").mkdir(parents=True)
        refused("2 beside it", "--start-afresh")
        (second / "dense").rmdir()
        self.assertEqual(tree(self.private), killed)
        # A file the checkpoint was made from changed: the engine refuses it, and it is kept.
        manifest_p = paths.build_manifest_path(STORE_ID, root=self.private)
        later = manifest_p.stat().st_mtime_ns + 10**9
        os.utime(manifest_p, ns=(later, later))
        with self.assertRaises(run.StepExecutionError) as raised:
            self.go()
        self.assertIn("is kept", str(raised.exception))
        self.assertIn("a parameter or input changed", str(raised.exception))
        self.assertTrue((paths.completion_checkpoint_path(STORE_ID, root=self.private) / "spill").is_file())

        self.go(start_afresh=True)
        self.assertEqual(self.info(self.live)["release_id"], NEW)
        self.assertNotIn("--resume", self.record("build")["argv"])

    @contextlib.contextmanager
    def host(self, logged: list[tuple[int, bytes, int]], booted: int) -> Iterator[None]:
        """A host whose login records hold `logged`, started last at `booted`."""
        (self.td / "stat").write_text(f"cpu 1\nbtime {booted}\n")
        (self.td / "wtmp").write_bytes(b"".join(recomplete.WTMP_RECORD.pack(*entry) for entry in logged))
        with mock.patch.object(recomplete, "PROC_STAT", self.td / "stat"), \
                mock.patch.object(recomplete, "WTMP", self.td / "wtmp"):
            yield

    def test_a_study_file_repaired_before_the_build_began_does_not_stop_it_continuing(self) -> None:
        self.b = self.recipe("new-panel", revision=2, checkpoint=True)
        with self.assertRaises(run.StepExecutionError):
            self.go(env={"FAKE_FAIL": "build-hybrid"})
        self.source.write_bytes(b"repaired")
        self.stop_build("killed")
        self.go()
        self.assertEqual(self.record("build")["argv"][-1], "--resume")

    def test_a_saved_build_is_not_continued_over_changed_study_files_or_a_crash(self) -> None:
        self.b = self.recipe("new-panel", revision=2, checkpoint=True)
        killed = self.stop_build("killed")
        manifest_p = paths.build_manifest_path(STORE_ID, root=self.private)
        with open(manifest_p, encoding="utf-8", newline="") as handle:
            (source,) = [Path(row["source_file"]) for row in csv.DictReader(handle, delimiter="\t")]
        self.assertEqual(source, self.source)
        for name in ("fold.done", "dense_bands.done"):
            marker = paths.completion_checkpoint_path(STORE_ID, root=self.private) / name
            marker.write_text(name)
            wrote = int(marker.stat().st_mtime)
            crash, restart = (2, b"reboot", wrote + 60), (2, b"reboot", wrote + 9000)
            shutdown = (1, b"shutdown", wrote + 30)
            for logged, booted, refused in (
                ([crash], wrote + 60, True), ([crash, (1, b"shutdown", wrote + 8000), restart], wrote + 9000, True),
                ([], wrote + 60, True), ([shutdown, crash], wrote + 60, False), ([restart], wrote + 9000, False),
            ):
                with self.subTest(name=name, logged=logged), self.host(logged, booted):
                    if refused:
                        self.assert_refused("crashed and restarted", written=True)
                    else:
                        self.go(dry_run=True)
                        self.assertIn("continues from", self.out)
            marker.unlink()
        # Another file under the same name, older than the one the build read.
        other = self.td / "other"
        other.write_bytes(b"other")
        os.utime(other, (1, 1))
        other.replace(source)
        self.assert_refused("study files have changed", str(source), written=True)
        self.assertEqual(tree(self.private), killed)

    def test_an_open_attempt_outlives_its_recipe_and_a_dry_run_says_if_it_would_continue(self) -> None:
        self.b = self.recipe("new-panel", revision=2)
        self.go()
        self.b = self.recipe("old-panel", revision=3, checkpoint=True)
        (self.live / "info.json").write_text(json.dumps(
            {**self.info(self.live), "format_version": "0.4.0", "completion_state": "reference_completed"}))
        killed = self.stop_build("killed")

        self.b = self.recipe("new-panel", revision=2)
        self.assertIsNone(self.go())
        self.assertIn("is kept", self.out)
        self.assertEqual(tree(self.private), killed)

        self.b = self.recipe("new-panel", revision=3, checkpoint=True)
        self.assert_refused("another steps", written=True, dry_run=True)
        self.go(dry_run=True, start_afresh=True)
        self.assertNotIn("continues", self.out)
        self.assertEqual(tree(self.private), killed)

    def test_a_run_stopped_as_it_made_the_private_root_starts_again(self) -> None:
        self.b = self.recipe("new-panel", revision=2)
        self.private.mkdir(parents=True)
        self.go()
        self.assertEqual(self.info(self.live)["release_id"], NEW)

    def test_a_finished_build_no_record_names_is_kept(self) -> None:
        self.b = self.recipe("new-panel", revision=2, checkpoint=True)
        left = self.stop_build("unrecorded")
        self.assert_refused("no successful record", "--start-afresh", written=True)
        self.assertEqual(tree(self.private), left)


class HybridTest(DenseTest):
    """The same route: only the engine's two Store-writing commands know the layout (#665)."""

    LAYOUT = "hybrid"

    def test_an_unreviewed_engine_is_refused_before_the_extraction(self) -> None:
        with mock.patch.object(release_identity, "reviewed_producers", return_value={}):
            self.assert_refused("not an engine reviewed")


if __name__ == "__main__":
    unittest.main()
