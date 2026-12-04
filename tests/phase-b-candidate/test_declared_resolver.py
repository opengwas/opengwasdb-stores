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
import shutil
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
    render_build_yaml,
    resolver_settings,
    resolver_settings_digest,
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
    executable = root / "bin" / "opengwasdb"
    executable.parent.mkdir()
    shutil.copy2(FAKE_RESOLVER, executable)
    return executable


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

    def test_the_digest_is_the_declared_resolvers_own(self) -> None:
        self._declare()
        config = self._config()
        settings = resolver_settings(config)
        files = {
            str(path): _sha256(path.read_bytes())
            for path in (
                Path(self._flag(settings, "--ancestry-reference")),
                Path(self._flag(settings, "--ancestry-groups")),
                self.resolver_axis,
            )
        }
        payload = {
            "settings": settings,
            "file_sha256": files,
            "opengwasdb_version": PRIOR_VERSION,
            "opengwasdb_resolver_sha256": _sha256(PRIOR_MODULE),
        }
        expected = _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(
            resolver_settings_digest(
                settings, tool_identity=candidate_workflow.resolver_tool_identity(config)
            ),
            expected,
        )

    def test_the_contract_names_the_declared_resolver(self) -> None:
        self._declare()
        contract = compute_resolution_contract(self._config())
        self.assertEqual(contract["opengwasdb_version"], PRIOR_VERSION)
        self.assertEqual(contract["opengwasdb_resolver_sha256"], _sha256(PRIOR_MODULE))
        self.assertEqual(contract["opengwasdb_executable"], str(self.executable))
        self.assertEqual(contract["opengwasdb_commit"], PRIOR_COMMIT)

    def test_a_config_without_the_block_keeps_its_contract_and_settings(self) -> None:
        config = self._config()
        self.assertIsNone(config.base.resolver)
        contract = compute_resolution_contract(config)
        self.assertNotIn("opengwasdb_executable", contract)
        self.assertNotIn("opengwasdb_commit", contract)
        self.assertEqual(
            candidate_workflow.resolver_tool_identity(config),
            candidate_workflow._opengwasdb_tool_identity(),
        )
        self.assertEqual(self._flag(resolver_settings(config), "--variant-reference"), str(self.build_axis))

    def test_an_install_recording_another_commit_is_refused_by_name(self) -> None:
        self._declare(commit="2" * 40)
        with self.assertRaisesRegex(CandidateError, f"{PRIOR_COMMIT}.*{'2' * 40}|{'2' * 40}.*{PRIOR_COMMIT}"):
            compute_resolution_contract(self._config())

    def test_an_executable_with_no_resolver_module_is_refused(self) -> None:
        (self.executable.parents[1] / "lib" / "python3.12" / "site-packages" / "opengwasdb"
         / "build" / "resolve_manifest.py").unlink()
        self._declare()
        with self.assertRaisesRegex(CandidateError, "resolve_manifest.py"):
            compute_resolution_contract(self._config())

    # -- end to end -------------------------------------------------------------------

    def _generate(self, *args: str):
        return _run_cli(
            self.fixture, *args, resolver="opengwasdb",
            extra_env={"FAKE_RESOLVER_VERSION": PRIOR_VERSION},
        )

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
        self.assertEqual(
            resolver["settings_digest"],
            resolver_settings_digest(
                resolver_settings(self._config()),
                tool_identity=candidate_workflow.resolver_tool_identity(self._config()),
            ),
        )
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

    def test_verify_fails_when_the_declared_install_changes_under_the_receipt(self) -> None:
        self._declare()
        self.assertEqual(self._generate("--stage", "resolve").returncode, 0)
        module = (self.executable.parents[1] / "lib" / "python3.12" / "site-packages"
                  / "opengwasdb" / "build" / "resolve_manifest.py")
        module.write_bytes(PRIOR_MODULE + b"# edited\n")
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
        self.assertTrue(any("opengwasdb_resolver_sha256" in f for f in failures), failures)
        emitted = self._generate("--stage", "emit")
        self.assertNotEqual(emitted.returncode, 0)
        self.assertFalse((self.fixture.registry_root / STORE_ID).exists())

    def test_a_second_run_reuses_every_record(self) -> None:
        self._declare()
        self.assertEqual(self._generate("--stage", "resolve").returncode, 0)
        log = self.fixture.root / "second.log"
        second = _run_cli(
            self.fixture, "--stage", "resolve", resolver="opengwasdb", resolved_log=log,
            extra_env={"FAKE_RESOLVER_VERSION": PRIOR_VERSION},
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        # Only the fixture's controlled failure, which the resolver always re-runs.
        self.assertEqual(log.read_text().split(), ["GCST90000008"])


if __name__ == "__main__":
    unittest.main()
