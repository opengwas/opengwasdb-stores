#!/usr/bin/env python3
"""A release config may name the resolver its Resolution Records come from (#557).

OGS-00011's 0.4.0 bundle keeps its 0.3.0 resolution (owner ruling, 4 Dec 2026):
its records were resolved by opengwasdb 0.14.1 against the format-1 gnomAD
list, while its Build Recipe names the pinned engine's format-2 CPRA list. The
release config's ``resolver`` block says so: the ``executable`` that resolves,
the ``commit`` its install must record, and the resolver's own
``variant-reference``. Then the settings digest, the resolution contract and
``verify`` all read that resolver's identity from its install, so the existing
checkpoint is found and its records reused, and ``build.yaml`` still carries the
build's own options. ``verify`` is not weakened: an install that changes under
the receipt fails it, as an edited record does. A config without the block
resolves exactly as before.

Expected digests are computed here from the files' bytes, not by the code under
test.

Run from the repository root:
    python3 tests/phase-b-candidate/test_declared_resolver.py
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from manifest_generation import candidate_workflow
from manifest_generation.candidate_workflow import (
    CandidateError,
    compute_resolution_contract,
    derive_resolver_manifest,
    load_candidate_configuration,
    read_analysis_metadata,
    release_checkpoint_digest,
    render_build_yaml,
    resolver_settings,
    verify_records,
)
from manifest_generation.release_config import ReleaseConfigError
from manifest_generation.source_inventory import read_inventory

from test_phase_b_candidate import (  # sibling suite's fixture helpers
    FAKE_RESOLVER,
    REPO_ROOT,
    STORE_ID,
    FixtureBuilder,
    _receipt_of,
    _run_cli,
)

PRIOR_VERSION = "0.14.1"
PRIOR_COMMIT = "1" * 40
PRIOR_MODULE = b"# the prior engine's resolve_manifest.py\n"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _prior_install(root: Path, *, version: str = PRIOR_VERSION, commit: str = PRIOR_COMMIT) -> Path:
    """An opengwasdb install laid out as pixi lays one out, with the fake resolver as its executable."""
    site = root / "lib" / "python3.12" / "site-packages"
    module = site / "opengwasdb" / "build" / "resolve_manifest.py"
    module.parent.mkdir(parents=True)
    module.write_bytes(PRIOR_MODULE)
    dist_info = site / f"opengwasdb-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: opengwasdb\nVersion: {version}\n")
    (dist_info / "direct_url.json").write_text(
        json.dumps({"url": "https://github.com/opengwas/opengwasdb",
                    "vcs_info": {"vcs": "git", "commit_id": commit}})
    )
    # As pixi writes it: a launcher whose shebang names the install's own
    # interpreter, here a link to this one, so the fake runs in this environment.
    (root / "bin").mkdir()
    os.symlink(sys.executable, root / "bin" / "python3")
    executable = root / "bin" / "opengwasdb"
    body = FAKE_RESOLVER.read_text(encoding="utf-8").split("\n", 1)[1]
    executable.write_text(f"#!{root / 'bin' / 'python3'}\n" + body, encoding="utf-8")
    executable.chmod(0o755)
    return executable


def _module(executable: Path) -> Path:
    return executable.parents[1] / "lib" / "python3.12" / "site-packages" / "opengwasdb" / "build" / "resolve_manifest.py"


class DeclaredResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="declared-resolver-")
        self.fixture = FixtureBuilder(Path(self._tmp.name)).build()
        self.executable = _prior_install(self.fixture.root / "prior-env")
        self.build_axis = self.fixture.root / "reference" / "variants.cpra.txt.gz"
        self.build_axis.write_bytes(b"format-2 axis\n")
        self.resolver_axis = self.fixture.root / "reference" / "variants.txt.gz"
        self.resolver_axis.write_bytes(b"format-1 axis\n")
        self.original_document = yaml.safe_load(self.fixture.config_path.read_text(encoding="utf-8"))

        def edit(document: dict) -> None:
            document["build"]["options"]["variant-reference"] = str(self.build_axis)

        self._edit_config(edit)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _edit_config(self, edit) -> None:
        document = yaml.safe_load(self.fixture.config_path.read_text(encoding="utf-8"))
        edit(document)
        self.fixture.config_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    def _declare(self, **block: object) -> None:
        declared = {
            "executable": str(self.executable),
            "commit": PRIOR_COMMIT,
            "variant-reference": str(self.resolver_axis),
            **block,
        }
        declared = {key: value for key, value in declared.items() if value is not None}

        def edit(document: dict) -> None:
            document["resolver"] = declared

        self._edit_config(edit)

    def _config(self):
        return load_candidate_configuration(self.fixture.config_path, REPO_ROOT)

    def _flag(self, settings: list[str], flag: str) -> str | None:
        return settings[settings.index(flag) + 1] if flag in settings else None

    # -- the release config ---------------------------------------------------------

    def test_the_block_is_read_and_its_keys_are_gated(self) -> None:
        self._declare()
        declared = self._config().base.resolver
        self.assertEqual(declared.executable, str(self.executable))
        self.assertEqual(declared.commit, PRIOR_COMMIT)
        self.assertEqual(declared.variant_reference, str(self.resolver_axis))
        self._declare(n_workers=4)
        with self.assertRaisesRegex(ReleaseConfigError, "n_workers"):
            self._config()

    def test_the_executable_must_be_an_absolute_path_and_the_commit_exact(self) -> None:
        self._declare(executable="bin/opengwasdb")
        with self.assertRaisesRegex(ReleaseConfigError, "resolver.executable"):
            self._config()
        self._declare(commit="1230629a")
        with self.assertRaisesRegex(ReleaseConfigError, "resolver.commit"):
            self._config()
        self._declare(commit=None)
        with self.assertRaisesRegex(ReleaseConfigError, "commit"):
            self._config()

    # -- the resolver's settings and identity -----------------------------------------

    def test_the_resolver_reads_its_own_axis_and_the_build_keeps_its_own(self) -> None:
        self._declare()
        config = self._config()
        self.assertEqual(self._flag(resolver_settings(config), "--variant-reference"), str(self.resolver_axis))
        build = render_build_yaml(STORE_ID, config)
        self.assertEqual(build["build"]["options"]["variant-reference"], str(self.build_axis))

    def test_without_a_declared_axis_the_resolver_reads_the_builds(self) -> None:
        self._declare(**{"variant-reference": None})
        self.assertEqual(
            self._flag(resolver_settings(self._config()), "--variant-reference"), str(self.build_axis)
        )

    def _expected_digest(self) -> str:
        """The digest from the fixture's declared values and file bytes, not from production code."""
        reference = self.fixture.root / "reference"
        settings = [
            "--ancestry-reference", str(reference / "ref_freqs.tsv.gz"),
            "--ancestry-groups", str(reference / "ancestry_groups.tsv"),
            "--reference-build", "GRCh38",
            "--variant-reference", str(self.resolver_axis),
            "--default-source-reader-capability", "opengwasdb.gwas-ssf",
            "--maf-floor", "0.01", "--tau", "0.5", "--delta", "0.2",
            "--n-min", "5000", "--residual-max", "0.06",
        ]
        files = {
            str(path): _sha256(path.read_bytes())
            for path in (reference / "ref_freqs.tsv.gz", reference / "ancestry_groups.tsv", self.resolver_axis)
        }
        payload = {
            "settings": settings,
            "file_sha256": files,
            "opengwasdb_version": PRIOR_VERSION,
            "opengwasdb_resolver_sha256": _sha256(PRIOR_MODULE),
        }
        return _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())

    def test_the_digest_is_the_declared_resolvers_own(self) -> None:
        self._declare()
        self.assertEqual(release_checkpoint_digest(self._config()), self._expected_digest())

    def test_the_contract_names_the_declared_resolver(self) -> None:
        self._declare()
        contract = compute_resolution_contract(self._config())
        self.assertEqual(contract["opengwasdb_version"], PRIOR_VERSION)
        self.assertEqual(contract["opengwasdb_resolver_sha256"], _sha256(PRIOR_MODULE))
        self.assertEqual(contract["opengwasdb_executable"], str(self.executable))
        self.assertEqual(contract["opengwasdb_commit"], PRIOR_COMMIT)
        self.assertEqual(contract["resolver_variant_reference"], str(self.resolver_axis))
        self.assertEqual(contract["resolver_variant_reference_sha256"], _sha256(b"format-1 axis\n"))

    def test_a_config_without_the_block_keeps_its_contract_and_settings(self) -> None:
        config = self._config()
        self.assertIsNone(config.base.resolver)
        contract = compute_resolution_contract(config)
        self.assertNotIn("opengwasdb_executable", contract)
        self.assertNotIn("opengwasdb_commit", contract)
        self.assertNotIn("resolver_variant_reference", contract)
        self.assertEqual(
            candidate_workflow.resolver_tool_identity(config),
            candidate_workflow._opengwasdb_tool_identity(),
        )
        self.assertEqual(self._flag(resolver_settings(config), "--variant-reference"), str(self.build_axis))

    def test_an_install_recording_another_commit_is_refused_by_name(self) -> None:
        self._declare(commit="2" * 40)
        with self.assertRaisesRegex(CandidateError, f"{PRIOR_COMMIT}.*{'2' * 40}|{'2' * 40}.*{PRIOR_COMMIT}"):
            compute_resolution_contract(self._config())

    def test_an_explicit_null_block_or_axis_is_refused_by_name(self) -> None:
        def null_block(document: dict) -> None:
            document["resolver"] = None

        self._edit_config(null_block)
        with self.assertRaisesRegex(ReleaseConfigError, r"resolver is null"):
            self._config()
        self._declare(**{"variant-reference": None})

        def null_axis(document: dict) -> None:
            document["resolver"]["variant-reference"] = None

        self._edit_config(null_axis)
        with self.assertRaisesRegex(ReleaseConfigError, r"resolver.variant-reference is null"):
            self._config()

    def test_a_removed_executable_is_refused(self) -> None:
        self._declare()
        self.executable.unlink()
        with self.assertRaisesRegex(CandidateError, "is not an executable file"):
            compute_resolution_contract(self._config())

    def test_a_launcher_that_is_not_the_declared_installs_is_refused(self) -> None:
        self._declare()
        self.executable.write_text("#!/usr/bin/env python3\n" + FAKE_RESOLVER.read_text().split("\n", 1)[1])
        with self.assertRaisesRegex(CandidateError, "not a launcher of the install"):
            compute_resolution_contract(self._config())

    def _link_to_another_install(self) -> None:
        """Replace the declared launcher by a link to another install whose metadata and module match."""
        other = _prior_install(self.fixture.root / "other-env")
        self.executable.unlink()
        os.symlink(other, self.executable)

    def test_a_launcher_linked_into_another_install_is_refused(self) -> None:
        self._declare()
        self._link_to_another_install()
        with self.assertRaisesRegex(CandidateError, "leaves the install"):
            compute_resolution_contract(self._config())

    def test_a_launcher_whose_interpreter_is_gone_is_refused(self) -> None:
        self._declare()
        (self.executable.parent / "python3").unlink()
        with self.assertRaisesRegex(CandidateError, "interpreter .* is not an executable file"):
            compute_resolution_contract(self._config())

    def test_an_executable_with_no_resolver_module_is_refused(self) -> None:
        _module(self.executable).unlink()
        self._declare()
        with self.assertRaisesRegex(CandidateError, "resolve_manifest.py"):
            compute_resolution_contract(self._config())

    # -- end to end -------------------------------------------------------------------

    def _generate(self, *args: str, git_hash: str = PRIOR_COMMIT, **kwargs):
        return _run_cli(
            self.fixture, *args, resolver="opengwasdb",
            extra_env={"FAKE_RESOLVER_VERSION": PRIOR_VERSION, "FAKE_RESOLVER_GIT_HASH": git_hash},
            **kwargs,
        )

    def _verify(self) -> list[str]:
        config = self._config()
        rows = read_inventory(self.fixture.inventory_path)
        manifest = derive_resolver_manifest(
            rows, config,
            read_analysis_metadata(self.fixture.provenance_path, [r.analysis_id for r in rows if r.ready]),
        )
        run_root = self.fixture.work_root / STORE_ID / "resolver"
        _, failures = verify_records(
            manifest,
            config=config,
            manifest_path=run_root / "analyses.tsv",
            receipt_path=run_root / "resolution_receipt.json",
            index_path=run_root / "index.json",
        )
        return failures

    def _assert_emit_refused(self) -> None:
        emitted = self._generate("--stage", "emit")
        self.assertNotEqual(emitted.returncode, 0)
        self.assertFalse((self.fixture.registry_root / STORE_ID).exists())

    def _resolved(self) -> None:
        self._declare()
        result = self._generate("--stage", "resolve")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._verify(), [])

    def test_a_candidate_resolves_with_the_declared_resolver_and_emits(self) -> None:
        self._declare()
        result = self._generate()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = _receipt_of(self.fixture)
        resolver = receipt["resolver"]
        self.assertEqual(resolver["argv"][0], str(self.executable))
        self.assertEqual(self._flag(resolver["argv"], "--variant-reference"), str(self.resolver_axis))
        self.assertIsNone(resolver["override"])
        self.assertEqual(resolver["opengwasdb_version"], PRIOR_VERSION)
        self.assertEqual(resolver["opengwasdb_git_hash"], PRIOR_COMMIT)
        self.assertEqual(resolver["checkpoint_digest"], self._expected_digest())
        directory = self.fixture.registry_root / STORE_ID
        release = yaml.safe_load((directory / "release.yaml").read_text())
        self.assertEqual(release["source_snapshot"]["resolver_opengwasdb_version"], PRIOR_VERSION)
        self.assertTrue(any(str(self.executable) in command for command in release["generator"]["commands"]))
        build = yaml.safe_load((directory / "build.yaml").read_text())
        self.assertEqual(build["build"]["options"]["variant-reference"], str(self.build_axis))
        with (directory / "sidecars" / "reference_overlap.tsv").open(newline="") as handle:
            axes = {row["variant_reference"] for row in csv.DictReader(handle, delimiter="\t")}
        self.assertEqual(axes, {str(self.resolver_axis)})

    def test_the_pinned_lock_does_not_refuse_the_declared_resolver_but_its_commit_does(self) -> None:
        self._declare(commit="2" * 40)
        result = self._generate("--stage", "resolve")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("2" * 40, result.stderr)
        self.assertFalse((self.fixture.work_root / STORE_ID / "resolver" / "resolve.log").exists())

    def test_resolve_refuses_an_index_from_another_commit_than_the_declared(self) -> None:
        self._declare()
        result = self._generate("--stage", "resolve", git_hash="testgithash")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("testgithash", result.stderr)
        self.assertIn(PRIOR_COMMIT, result.stderr)
        self.assertFalse((self.fixture.work_root / STORE_ID / "resolver" / "resolution_receipt.json").exists())

    def test_verify_refuses_a_changed_resolver_module(self) -> None:
        self._resolved()
        _module(self.executable).write_bytes(PRIOR_MODULE + b"# edited\n")
        self.assertTrue(any("opengwasdb_resolver_sha256" in f for f in self._verify()))
        self._assert_emit_refused()

    def test_verify_refuses_a_removed_executable(self) -> None:
        self._resolved()
        self.executable.unlink()
        self.assertTrue(any("is not an executable file" in f for f in self._verify()), self._verify())
        self._assert_emit_refused()

    def test_verify_refuses_a_launcher_linked_into_another_install(self) -> None:
        self._resolved()
        self._link_to_another_install()
        self.assertTrue(any("leaves the install" in f for f in self._verify()), self._verify())
        self._assert_emit_refused()

    def test_verify_refuses_a_launcher_whose_interpreter_is_gone(self) -> None:
        self._resolved()
        (self.executable.parent / "python3").unlink()
        self.assertTrue(any("is not an executable file" in f for f in self._verify()), self._verify())
        self._assert_emit_refused()

    def test_verify_refuses_a_changed_resolver_axis_path(self) -> None:
        self._resolved()
        moved = self.fixture.root / "reference" / "variants-copy.txt.gz"
        moved.write_bytes(self.resolver_axis.read_bytes())

        def edit(document: dict) -> None:
            document["resolver"]["variant-reference"] = str(moved)

        self._edit_config(edit)
        self.assertTrue(any("resolver_variant_reference was" in f for f in self._verify()), self._verify())
        self._assert_emit_refused()

    def test_verify_refuses_changed_resolver_axis_bytes(self) -> None:
        self._resolved()
        self.resolver_axis.write_bytes(b"another axis\n")
        self.assertTrue(any("resolver_variant_reference_sha256" in f for f in self._verify()), self._verify())
        self._assert_emit_refused()

    def test_verify_refuses_a_missing_resolver_axis(self) -> None:
        self._resolved()
        self.resolver_axis.unlink()
        failures = self._verify()
        self.assertTrue(any(str(self.resolver_axis) in f for f in failures), failures)
        self._assert_emit_refused()

    def _edit_index(self, key: str, value: str) -> None:
        index = self.fixture.work_root / STORE_ID / "resolver" / "index.json"
        data = json.loads(index.read_text())
        data[key] = value
        index.write_text(json.dumps(data))

    def test_verify_refuses_an_index_whose_version_differs_from_the_receipt(self) -> None:
        self._resolved()
        self._edit_index("opengwasdb_version", "0.99.0")
        self.assertTrue(any("opengwasdb_version '0.99.0'" in f for f in self._verify()), self._verify())
        self._assert_emit_refused()

    def test_verify_refuses_an_index_whose_commit_differs_from_the_receipt(self) -> None:
        self._resolved()
        self._edit_index("opengwasdb_git_hash", "2" * 40)
        self.assertTrue(any("opengwasdb_git_hash '" + "2" * 40 in f for f in self._verify()), self._verify())
        self._assert_emit_refused()

    def test_a_second_run_reuses_every_record(self) -> None:
        self._declare()
        self.assertEqual(self._generate("--stage", "resolve").returncode, 0)
        log = self.fixture.root / "second.log"
        second = self._generate("--stage", "resolve", resolved_log=log)
        self.assertEqual(second.returncode, 0, second.stderr)
        # Only the fixture's controlled failure, which the resolver always re-runs.
        self.assertEqual(log.read_text().split(), ["GCST90000008"])



class GeneratorCommandsTests(unittest.TestCase):
    """release.yaml's generator.commands reproduce the bundle in order (#557 review)."""

    def test_a_split_run_records_the_resolve_stage_then_the_emit(self) -> None:
        """The resolve stage runs the resolver, so its argv is evidence in the receipt, not a command."""
        with tempfile.TemporaryDirectory(prefix="generator-commands-") as tmp:
            fixture = FixtureBuilder(Path(tmp)).build()
            self.assertEqual(_run_cli(fixture, "--stage", "resolve").returncode, 0)
            emitted = _run_cli(fixture, "--stage", "emit")
            self.assertEqual(emitted.returncode, 0, emitted.stderr)
            release = yaml.safe_load((fixture.registry_root / STORE_ID / "release.yaml").read_text())
            commands = release["generator"]["commands"]
            self.assertEqual(len(commands), 2, commands)
            self.assertIn("generate_candidate", commands[0])
            self.assertIn("--stage resolve", commands[0])
            self.assertIn("--stage emit", commands[1])
            self.assertFalse(any("resolve-analyses" in command for command in commands), commands)
            self.assertIn("resolve-analyses", _receipt_of(fixture)["resolver"]["argv"])

    def test_a_single_run_records_itself_then_its_resolver(self) -> None:
        with tempfile.TemporaryDirectory(prefix="generator-commands-") as tmp:
            fixture = FixtureBuilder(Path(tmp)).build()
            self.assertEqual(_run_cli(fixture).returncode, 0)
            release = yaml.safe_load((fixture.registry_root / STORE_ID / "release.yaml").read_text())
            commands = release["generator"]["commands"]
            self.assertEqual(len(commands), 2, commands)
            self.assertIn("generate_candidate", commands[0])
            self.assertIn("resolve-analyses", commands[1])


if __name__ == "__main__":
    unittest.main()
