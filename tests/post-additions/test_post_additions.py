#!/usr/bin/env python3
"""Adding a published Store's missing post steps in place, with no rebuild (#528, ADR 0044).

These tests need no engine. `opengwasdb` is a stub install on PATH, pinned by
patching the locked commit, that answers `info` and `validate --format json`
from files each fixture Store carries and adds a marker file for
`build-dense-rho`, `clump` and `regenerate-overview`. The published release is
written from the recipe's own plan: its records, its register record and its
Validation Record, as `register` writes them. Store contents are the engine's to
test; the one real-engine run of this mode is `tests/clumps-pipeline`'s
`AddedInPlaceTest`.

The fixture's recipe declares `overview` and an `hm3` Indexed Variant Subset,
as every hosted Dense recipe does, and then gains `post.rho`, `post.clumps` and
its LD Store mapping. They hold the mode to the issue and its review:

1. The plan is the missing steps, the regenerated `overview`, `validate` and
   the register; one run adds them, the old Store goes under `replaced/<UTC>/`,
   and the new Validation Record records `has_rho`, `has_clumps` and the
   lineage. A second run, `release all` and a direct Snakemake dry run all do
   nothing, though the `hm3` record is now older than the `clump` record before it.
2. "Up to date" needs current evidence: a missing `validate` record, or a
   `clump` record planned with another LD Store mapping, is planned again.
3. A failure before the marker (a failing step; SIGTERM, repeated during the
   rollback) leaves the published Store, `records/` and `validation.yaml`
   byte-identical; an interruption after it is reported as pending and the next
   run finishes it.
4. A 0.2.x Store, a changed Store-writing step, a filesystem with no reflink and
   a symlinked Store are refused before anything is staged; a rewritten Store is
   held to ADR 0043's deviation rule.

Run from the repository root:
    pixi run -e dev test --suite post-additions
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "workflow"))

from test_workflow import create_dense_fixture_store  # noqa: E402

from ogstores import (  # noqa: E402
    bundle,
    engine,
    manifest,
    paths,
    post_additions,
    register,
    release,
    run,
    staged_publication,
)
from ogstores.plan import plan  # noqa: E402

STORE_ID = "OGS-99528"
ENGINE_COMMIT = "5" * 40
RELEASE_ID = "rel-1"
N_LOCI = 3

STUB = """#!{python}
import json, sys
from pathlib import Path
known = ("build-indexed-subset", "info", "validate", "build-dense-rho", "clump", "regenerate-overview", "recount-top-hits")
command = sys.argv[1]
if sys.argv[2:] == ["--help"]:
    sys.exit(0 if command in known else 2)
store = Path(sys.argv[2])
if (store / f"stub-fail-{{command}}").exists():
    print(f"{{command}} failed on purpose", file=sys.stderr)
    sys.exit(1)
if command == "info":
    info = json.loads((store / "stub-info.json").read_text())
    if "--fingerprint" in sys.argv:  # the engine's: file sizes and metadata, not bytes (#627)
        info["fingerprint"] = {{"algorithm": "stub", "sha256": str(sorted(
            (str(p.relative_to(store)), p.stat().st_size) for p in store.rglob("*") if p.is_file()))}}
    print(json.dumps(info))
elif command == "validate":
    payload = (store / "stub-validate.json").read_text().strip()
    print(payload)
    sys.exit(0 if json.loads(payload)["ok"] else 1)
elif command == "build-indexed-subset":
    (store / sys.argv[3]).write_text("subset")
elif command == "build-dense-rho":
    (store / "rho").write_text("rho\\n")
elif command == "clump":
    (store / "clumps").write_text(" ".join(sys.argv[3:]) + "\\n")
    print(json.dumps({{"n_loci_5e8": {n_loci}, "n_unclumped_5e8": 0}}))
elif command == "recount-top-hits":
    (store / "recount").write_text("after-rho" if (store / "rho").exists() else "before-rho")
elif command == "regenerate-overview":
    (store / "overview.html").write_text("rho" if (store / "rho").exists() else "no rho")
else:
    sys.exit(2)
"""


def finding(rule: str, severity: str, message: str) -> dict[str, str]:
    return {"message": message, "rule": rule, "severity": severity, "target": "."}


def verdict(*findings: dict[str, str]) -> dict[str, Any]:
    errors = [f["message"] for f in findings if f["severity"] == "error"]
    warnings = [f["message"] for f in findings if f["severity"] == "warning"]
    return {"errors": errors, "findings": list(findings), "ok": not errors, "warnings": warnings}


NATIVE_WARNING = finding("eaf_orientation.unverified", "warning", "analysis 'a' stores EAF whose orientation is unverified")
DEVIATION_WARNING = finding("variant_table.source_alid", "warning", (
    "no row carries a source_alid [a deviation recorded by ogdb rewrite-release --convert-legacy, "
    "which converted this release from format_version 0.2.0 (release obs); a rebuild from source fixes it]"
))


def tree(root: Path) -> dict[str, tuple[int, bytes]]:
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(root.rglob("*")) if p.is_file()}


class Fixture:
    """One published Dense release with no Rho Matrix or Clumps, whose recipe then gains them."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.registry, self.root = tmp / "stores", tmp / "artifacts"
        self.store = paths.store_path(STORE_ID, root=self.root)
        self.store_dir = paths.store_dir(STORE_ID, root=self.root)
        self.records = paths.records_dir(STORE_ID, root=self.root)
        self.validation_yaml = self.registry / STORE_ID / "validation.yaml"
        self.ld_store = tmp / "ld-stores" / "EUR"
        self._engine()
        self._published()

    def _engine(self) -> None:
        bin_dir = self.tmp / "engine" / "bin"
        bin_dir.mkdir(parents=True)
        exe = bin_dir / "opengwasdb"
        exe.write_text(STUB.format(python=sys.executable, n_loci=N_LOCI))
        exe.chmod(0o755)
        dist = self.tmp / "engine" / "lib" / "python3.12" / "site-packages" / "opengwasdb-0.20.0.dist-info"
        dist.mkdir(parents=True)
        (dist / "direct_url.json").write_text(json.dumps(
            {"url": "https://github.com/opengwas/opengwasdb", "vcs_info": {"vcs": "git", "commit_id": ENGINE_COMMIT}}
        ))
        (dist / "METADATA").write_text("Name: opengwasdb\nVersion: 0.20.0\n")
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def _published(self) -> None:
        variant_list = self.tmp / "hm3.alid.txt"
        variant_list.write_text("1:100:A:G\n")
        create_dense_fixture_store(self.registry, STORE_ID, artifact_root=self.root, post_overview=True, trial=True)
        self.edit_recipe(lambda doc: doc.update({"indexed_subsets": [{
            "name": "hm3", "resource_id": "hapmap3-hg38", "variant_list": str(variant_list),
            "reference_assembly": "GRCh38",
        }]}))
        b = bundle.load(STORE_ID, registry_root=self.registry)
        manifest.materialise_build_manifest(
            b.analyses_path,
            paths.build_manifest_path(STORE_ID, root=self.root),
            paths.build_manifest_sidecar_path(STORE_ID, root=self.root),
        )
        self.store.mkdir(parents=True)
        (self.store / "data").write_text("published\n")
        (self.store / "overview.html").write_text("no rho")
        self.write_info("0.3.0")
        self.write_verdict(verdict())
        self.records.mkdir(parents=True)
        steps = plan(b, artifact_root=self.root)
        for step in steps:
            self.write_record(step.name, step.argv)
        run.write_record_atomically({
            "step": "register", "store_id": STORE_ID, "exit_code": 0, "success": True,
            "inputs": [str(paths.record_path(STORE_ID, s.name, root=self.root)) for s in steps],
            "outputs": [str(self.validation_yaml)], "published_store": str(self.store),
            "replaced_archive": None, "record_path": str(paths.record_path(STORE_ID, "register", root=self.root)),
            "opengwasdb_rev": ENGINE_COMMIT, "opengwasdb_version": "0.20.0", "opengwasdb_executable": "opengwasdb",
        }, paths.record_path(STORE_ID, "register", root=self.root))
        self.validation_yaml.write_text(yaml.safe_dump({
            "status": "passed", "validated_at": "2026-11-20T10:00:00Z",
            "validator": {"name": register.VALIDATOR_NAME, "version": f"opengwasdb@{ENGINE_COMMIT}"},
            "build_environment": {
                "opengwasdb_version": "0.20.0", "opengwasdb_commit": ENGINE_COMMIT, "python_version": "3.12",
                "platform": "linux",
                "engines": [{"opengwasdb_commit": ENGINE_COMMIT, "opengwasdb_version": "0.20.0",
                             "steps": [s.name for s in steps]}],
            },
            "observed": {"format_version": "0.3.0", "n_analyses": 1, "has_hm3": True, "has_rho": False,
                         "has_clumps": None, "build_elapsed_s": 100.0, "validate_status": "passed",
                         "completion_state": "observed_only"},
            "checks": {"store": "passed"}, "warnings": [], "errors": [],
        }, sort_keys=False))
        # The recipe now declares the Rho Matrix and the Clumps (#520 stream D).
        self.edit_recipe(lambda doc: doc["post"].update(
            {"rho": True, "clumps": True, "ld_stores": {"EUR": str(self.ld_store)}}
        ))

    def write_record(self, name: str, planned: list[str], **extra: Any) -> None:
        run.write_record_atomically({
            "step": name, "store_id": STORE_ID, "exit_code": 0, "success": True, "elapsed_seconds": 10.0,
            "argv": list(planned), "planned_argv": list(planned), "stdout": "", "stderr": "",
            "opengwasdb_rev": ENGINE_COMMIT, "opengwasdb_version": "0.20.0", "opengwasdb_executable": "opengwasdb",
            "record_path": str(paths.record_path(STORE_ID, name, root=self.root)), **extra,
        }, paths.record_path(STORE_ID, name, root=self.root))

    def write_info(self, format_version: str) -> None:
        (self.store / "stub-info.json").write_text(json.dumps({
            "format_version": format_version, "release_id": RELEASE_ID, "store_id": STORE_ID,
        }))

    def write_verdict(self, payload: dict[str, Any]) -> None:
        (self.store / "stub-validate.json").write_text(json.dumps(payload))

    def edit_recipe(self, edit) -> None:
        build_p = self.registry / STORE_ID / "build.yaml"
        document = yaml.safe_load(build_p.read_text(encoding="utf-8"))
        edit(document)
        build_p.write_text(yaml.safe_dump(document), encoding="utf-8")

    def edit_register(self, edit) -> None:
        register_p = paths.record_path(STORE_ID, "register", root=self.root)
        record = json.loads(register_p.read_text(encoding="utf-8"))
        edit(record)
        run.write_record_atomically(record, register_p)

    def bundle(self) -> bundle.Bundle:
        return bundle.load(STORE_ID, registry_root=self.registry)

    def assess(self) -> post_additions.Assessment | None:
        return post_additions.assess(self.bundle(), self.root)

    def state(self) -> dict[str, Any]:
        """The published Store, records/ and validation.yaml, byte for byte, and what lies beside them."""
        return {
            "store": tree(self.store),
            "records": tree(self.records),
            "validation.yaml": self.validation_yaml.read_bytes(),
            "beside": sorted(p.name for p in self.store_dir.iterdir() if p.name not in ("work", "tmp")),
        }


class PostAdditionsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fx = Fixture(self.tmp)
        snakemake_dir = self.tmp / "snakemake"
        snakemake_dir.mkdir()
        for patcher in (
            mock.patch.dict(os.environ, {"PATH": self.fx.path, release.SNAKEMAKE_DIRECTORY_ENV: str(snakemake_dir)}),
            mock.patch.object(engine, "locked_commit", return_value=ENGINE_COMMIT),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def release(self, *words: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = [*(words or (STORE_ID,)), "--config", f"registry_root={self.fx.registry}", f"artifact_root={self.fx.root}"]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = release.main(argv)
        return code, out.getvalue(), err.getvalue()

    def add(self) -> dict[str, Any] | None:
        """One addition through the module, Snakemake's metadata left alone."""
        assessment = self.fx.assess()
        assert assessment is not None
        return post_additions.add_post_steps(assessment, registry_root=self.fx.registry)

    def assert_untouched(self, before: dict[str, Any]) -> None:
        self.assertEqual(self.fx.state(), before)
        self.assertFalse(os.path.lexists(paths.partial_store_path(STORE_ID, root=self.fx.root)))
        self.assertEqual(run.pending_force_snapshots(STORE_ID, self.fx.root), [])
        self.assertFalse(paths.publication_marker(STORE_ID, root=self.fx.root).exists())

    def assert_refused(self, *phrases: str) -> None:
        before = self.fx.state()
        with self.assertRaises(post_additions.PostAdditionRefused) as raised:
            self.add()
        for phrase in phrases:
            self.assertIn(phrase, str(raised.exception))
        self.assert_untouched(before)


class TestAdding(PostAdditionsCase):

    def snakemake_jobs(self) -> list[str]:
        """The steps a direct `snakemake --dry-run` of the release schedules."""
        dry = subprocess.run(
            [sys.executable, "-m", "snakemake", "--snakefile", str(release.SNAKEFILE), "--dry-run", STORE_ID,
             "--config", f"registry_root={self.fx.registry}", f"artifact_root={self.fx.root}"],
            cwd=self.tmp / "snakemake", capture_output=True, text=True,
        )
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        return [job[2] or "" for job in release.scheduled_jobs(dry.stdout + dry.stderr)]

    def test_a_missing_overview_record_is_added(self) -> None:
        self.fx.edit_recipe(lambda doc: doc["post"].update({"rho": False, "clumps": False}))
        paths.record_path(STORE_ID, "overview", root=self.fx.root).unlink()

        self.assertEqual([s.name for s in self.fx.assess().steps], ["overview", "validate"])

    def test_an_in_place_addition_keeps_and_records_its_release_id(self) -> None:
        """An in-place addition is no new release (ADR 0044): `info`'s release_id is recorded, not reallocated (#627)."""
        self.fx.write_info("0.4.0")
        self.fx.write_verdict(verdict())
        self.fx.edit_recipe(lambda doc: doc["post"].update({"rho": False, "clumps": False}))
        paths.record_path(STORE_ID, "overview", root=self.fx.root).unlink()

        self.add()

        observed = yaml.safe_load(self.fx.validation_yaml.read_text(encoding="utf-8"))["observed"]
        self.assertEqual(observed["release_id"], RELEASE_ID)

    def test_a_staged_copy_reporting_another_release_is_not_published(self) -> None:
        """The copy an addition publishes is the release it adds to, as `info` reports it (#627)."""
        self.fx.write_info("0.4.0")
        self.fx.write_verdict(verdict())
        self.fx.edit_recipe(lambda doc: doc["post"].update({"rho": False, "clumps": False}))
        paths.record_path(STORE_ID, "overview", root=self.fx.root).unlink()
        before = self.fx.state()
        real = post_additions.store_info

        def substituted(path: Any, runner: Any = None, **flags: Any) -> dict[str, Any]:
            info = real(path, runner, **flags)
            return {**info, "release_id": "rel-2"} if flags.get("fingerprint") else info

        with mock.patch.object(post_additions, "store_info", substituted):
            with self.assertRaisesRegex(post_additions.PostAdditionRefused, "reports release 'rel-2'.*'rel-1'"):
                self.add()
        self.assert_untouched(before)

    def test_a_declared_indexed_subset_the_store_lacks_is_added(self) -> None:
        """An Indexed Variant Subset is re-runnable in place, like Rho and Clumps (#607; OGS-00016's HM3)."""
        self.fx.edit_recipe(lambda doc: (
            doc["post"].update({"rho": False, "clumps": False}),
            doc.update({"indexed_subsets": [{
                "name": "hm3", "resource_id": "hapmap3-hg38", "variant_list": "/fixture/hm3.cpra.txt",
                "reference_assembly": "GRCh38", "checksum": "a" * 64,
            }]}),
        ))
        self.assertEqual([s.name for s in self.fx.assess().steps], ["indexed-subset-hm3", "overview", "validate"])
        self.fx.write_info("0.4.0")
        previous = yaml.safe_load(self.fx.validation_yaml.read_text())
        previous["observed"]["has_hm3"] = False
        self.fx.validation_yaml.write_text(yaml.safe_dump(previous))
        self.add()
        self.assertTrue((self.fx.store / "hm3").is_file())
        self.assertIs(yaml.safe_load(self.fx.validation_yaml.read_text())["observed"]["has_hm3"], True)

    def test_a_release_still_to_complete_its_store_is_left_to_completion(self) -> None:
        """Completion comes first: a recipe that also gains `complete` is the own-id completion's (ADR 0037)."""
        self.fx.edit_recipe(lambda doc: doc.update(
            {"completion_state": "reference_completed", "complete": {"command": "complete-dense"}}
        ))
        self.assertIsNone(self.fx.assess())



class TestRecountTopHits(PostAdditionsCase):
    """A completed Hybrid's additions begin with `recount-top-hits` (opengwasdb#509, #532, ADR 0044)."""

    def completed_hybrid(self) -> None:
        """The fixture's Store stands for a completed Hybrid; `plan()` and the stub engine are the same."""
        patcher = mock.patch.object(post_additions, "_completed_hybrid", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_nothing_is_recounted_for_a_release_that_is_not_a_completed_hybrid(self) -> None:
        planned = [s.name for s in self.fx.assess().steps]
        self.assertNotIn("recount-top-hits", planned)

    def test_the_trigger_is_a_completed_hybrid_and_the_completion_phase_names_it(self) -> None:
        from types import SimpleNamespace

        def release(layout: str, completion_state: str, own: bool) -> Any:
            return SimpleNamespace(
                store_id=STORE_ID, layout=layout, completion_state=completion_state, completes_own_store=own
            )

        hybrid = release("hybrid", "reference_completed", True)
        step = post_additions._recount_step(hybrid, "completion", self.fx.root)
        assert step is not None
        self.assertEqual((step.name, step.phase), ("completion-recount-top-hits", "completion"))
        self.assertEqual(step.argv, ["opengwasdb", "recount-top-hits", str(self.fx.store)])
        # A completed Hybrid that published once, a two-id child, is the build phase's.
        child = post_additions._recount_step(release("hybrid", "reference_completed", False), "build", self.fx.root)
        assert child is not None
        self.assertEqual(child.name, "recount-top-hits")
        for other in (
            (release("hybrid", "observed_only", False), "build"),
            (release("dense", "reference_completed", True), "completion"),
            (release("ragged", "reference_completed", False), "build"),
        ):
            self.assertIsNone(post_additions._recount_step(other[0], other[1], self.fx.root))
        # The Observed-Only phase of a Hybrid that completes its own Store has nothing to recount.
        self.assertIsNone(post_additions._recount_step(hybrid, "build", self.fx.root))



class TestRefusals(PostAdditionsCase):
    def test_a_0_2_x_store_is_refused_before_staging(self) -> None:
        self.fx.write_info("0.2.3")
        self.assert_refused("format '0.2.3'", "Nothing was written")

    def test_a_changed_store_writing_step_is_refused(self) -> None:
        self.fx.edit_recipe(lambda doc: doc["build"]["options"].update({"source-assembly": "hg19"}))
        with self.assertRaises(post_additions.PostAdditionRefused) as raised:
            self.fx.assess()
        self.assertIn("`--source-assembly hg38` became `--source-assembly hg19`", str(raised.exception))

    def test_a_symlinked_store_is_refused_before_anything_is_copied(self) -> None:
        elsewhere = self.tmp / "elsewhere"
        self.fx.store.rename(elsewhere)
        self.fx.store.symlink_to(elsewhere)
        before = self.fx.state()

        with self.assertRaises(post_additions.PostAdditionRefused) as raised:
            self.add()

        self.assertIn("symlink", str(raised.exception))
        self.assertEqual(self.fx.state(), before)
        self.assertFalse(os.path.lexists(paths.partial_store_path(STORE_ID, root=self.fx.root)))


class TestRewrittenStores(PostAdditionsCase):
    """A Store `publish_rewrite` published is held to ADR 0043's deviation rule when it is republished."""

    def rewritten(self, *, convert_legacy: bool) -> None:
        rewrite_p = paths.record_path(STORE_ID, run.REWRITE_RELEASE_STEP, root=self.fx.root)
        self.fx.write_record(run.REWRITE_RELEASE_STEP, ["opengwasdb", "rewrite-release"])
        rewrite = {"record": str(rewrite_p), "convert_legacy": convert_legacy, "release_id": RELEASE_ID}
        self.fx.edit_register(lambda r: r.update({"inputs": [*r["inputs"], str(rewrite_p)], "rewrite": rewrite}))
        document = yaml.safe_load(self.fx.validation_yaml.read_text(encoding="utf-8"))
        self.fx.validation_yaml.write_text(yaml.safe_dump({**document, "rewrite": rewrite}, sort_keys=False))

    def test_a_rewrite_record_of_another_store_is_refused(self) -> None:
        """#527's rewrite identity check (`amendment._rewrite_changes`) is the shared walk's."""
        self.rewritten(convert_legacy=True)
        record_p = paths.record_path(STORE_ID, run.REWRITE_RELEASE_STEP, root=self.fx.root)
        record = json.loads(record_p.read_text(encoding="utf-8"))
        run.write_record_atomically({**record, "store_id": "OGS-00001"}, record_p)

        with self.assertRaises(post_additions.PostAdditionRefused) as raised:
            self.fx.assess()
        self.assertIn("'OGS-00001'", str(raised.exception))

    def test_a_conversion_recording_indel_order_still_gains_post_steps(self) -> None:
        """#527 refuses *completing* such a Store; adding a Rho Matrix or Clumps is not completion."""
        self.rewritten(convert_legacy=True)
        self.fx.edit_register(lambda r: r["rewrite"].update({"deviations": ["variant_table.indel_order"]}))

        self.assertEqual([s.name for s in self.fx.assess().steps], ["rho", "clump", "overview", "validate"])



class TestAStagedAddition(PostAdditionsCase):
    """A staged copy of a serving Store gains a Rho Matrix under the id it already has (ADR 0044, #627).

    Serving has served that id, and a staged publication is held to serving's
    history (`release_identity.require_unclaimed`). An addition keeps the
    release it adds to, so its own verified marker, and nothing else, lets
    that id through: when it is published, and when it is recovered.
    """

    def setUp(self) -> None:
        super().setUp()
        self.fx.write_info("0.4.0")
        self.fx.write_verdict(verdict())
        self.fx.ld_store.mkdir(parents=True)
        record = yaml.safe_load(self.fx.validation_yaml.read_text(encoding="utf-8"))
        record["observed"]["release_id"] = RELEASE_ID
        self.fx.validation_yaml.write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
        serving = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, serving, ignore_errors=True)
        (serving / "stores" / STORE_ID).mkdir(parents=True)
        shutil.copy2(self.fx.validation_yaml, serving / "stores" / STORE_ID / "validation.yaml")
        shutil.copytree(self.fx.store, paths.store_path(STORE_ID, root=serving / "artifacts"))
        patcher = mock.patch.dict(os.environ, {paths.SERVING_ARTIFACT_ROOT_ENV: str(serving / "artifacts"),
                                               paths.SERVING_REGISTRY_ROOT_ENV: str(serving / "stores")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.marker = paths.publication_marker(STORE_ID, root=self.fx.root)
        self.staged = paths.partial_store_path(STORE_ID, root=self.fx.root)

    def finish(self, by: str) -> Any:
        """What the entry point's `finish_publication` does with a staged root, its metadata aside."""
        return register.complete_publication(STORE_ID, self.fx.root, staged_registry=self.fx.registry, by=by)

    def add_staged(self, finish: Any) -> dict[str, Any] | None:
        assessment = self.fx.assess()
        assert assessment is not None
        return post_additions.add_post_steps(assessment, registry_root=self.fx.registry, finish=finish)

    def interrupted(self) -> None:
        def stop() -> None:
            raise KeyboardInterrupt
        with self.assertRaises(staged_publication.Interrupted):
            self.add_staged(stop)
        self.assertTrue(self.marker.exists())

    def assert_published(self) -> None:
        self.assertFalse(self.marker.exists())
        observed = yaml.safe_load(self.fx.validation_yaml.read_text(encoding="utf-8"))["observed"]
        self.assertEqual((observed["release_id"], observed["has_rho"]), (RELEASE_ID, True))
        self.assertTrue((self.fx.store / "rho").is_file())

    def test_it_is_published_under_the_id_it_keeps(self) -> None:
        self.add_staged(lambda: self.finish(register.BY_ROUTE))
        self.assert_published()

    def test_an_interrupted_one_is_recovered_by_its_operator(self) -> None:
        self.interrupted()
        self.assertIsNotNone(self.finish(register.BY_OPERATOR))
        self.assert_published()

    def test_an_interrupted_one_is_recovered_on_the_way(self) -> None:
        self.interrupted()
        self.assertIsNotNone(self.finish(register.BY_ROUTE))
        self.assert_published()

    def test_without_its_addition_evidence_the_id_is_a_collision(self) -> None:
        def no_entry(marker: dict[str, Any]) -> None:
            record = yaml.safe_load(marker["validation_yaml"])
            del record["post_additions"]
            marker["validation_yaml"] = yaml.safe_dump(record, sort_keys=False)

        def earlier_entry(marker: dict[str, Any]) -> None:  # an entry another addition wrote
            record = yaml.safe_load(marker["validation_yaml"])
            record["post_additions"][-1]["added_at"] = "2026-11-01T00:00:00Z"
            marker["validation_yaml"] = yaml.safe_dump(record, sort_keys=False)

        def another_release(marker: dict[str, Any]) -> None:  # the record it replaces published another id
            record = yaml.safe_load(marker["previous_validation"])
            record["observed"]["release_id"] = "rel-0"
            marker["previous_validation"] = yaml.safe_dump(record, sort_keys=False)

        for edit in (no_entry, earlier_entry, another_release):
            with self.subTest(edit=edit.__name__):
                if not self.marker.exists():
                    self.interrupted()
                marker = json.loads(self.marker.read_text(encoding="utf-8"))
                kept = json.dumps(marker)
                edit(marker)
                self.marker.write_text(json.dumps(marker), encoding="utf-8")
                with self.assertRaisesRegex(register.PublicationError, f"as release {RELEASE_ID}: .*already served"):
                    self.finish(register.BY_OPERATOR)
                self.assertTrue(self.marker.exists())
                self.assertTrue((self.staged / "rho").is_file())
                self.assertFalse((self.fx.store / "rho").exists())
                self.marker.write_text(kept, encoding="utf-8")

    def test_changed_content_is_refused(self) -> None:
        self.interrupted()
        (self.staged / "rho").write_text("another rho matrix\n")
        with self.assertRaisesRegex(register.PublicationError, "marker is kept"):
            self.finish(register.BY_OPERATOR)
        self.assertTrue(self.marker.exists())
        self.assertFalse((self.fx.store / "rho").exists())

if __name__ == "__main__":
    unittest.main()
