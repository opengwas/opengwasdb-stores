#!/usr/bin/env python3
"""Tests for ogstores.plan: pure Bundle -> list[Step] orchestration mapping.

Verifies:
- OGS-00003 Dense observed-only golden test against external JSON fixture.
- OGS-00004 and OGS-00005 Hybrid observed-only golden tests against external JSON fixtures.
- OGS-00006 and OGS-00007 Ragged SSF observed-only golden tests against external JSON fixtures.
- Single-id completion (ADR 0037): OGS-00003 (Dense), OGS-00011 (Hybrid, which declares the
  `complete` block itself from #334) and OGS-00006 (Ragged) plan both phases against golden
  fixtures, the build phase being the observed-only plan; a Ragged one's Observed-View Check
  takes the LD panel and ancestry its `complete` block declares, and a Ragged `complete`
  block that lacks either is refused.
- Committed registry (#211): the eight Dense-component bundles declare `hm3`, and
  the declared subset Step sits before overview/validate; the four Ragged-only
  bundles declare none and plan unchanged.
- Post-step sequencing: build -> top-hits (ragged only; a Dense build meets `true` inline, #357) -> rho (dense only) -> indexed-subset-<name> (Dense/Hybrid, when declared) -> overview (Dense/Hybrid only) -> validate.
- Hybrid top-hits policy: top hits are built inline during build-hybrid, so no redundant/invalid
  dense-root build-dense-top-hits step is planned; setting post.top_hits=true on Hybrid is rejected.
- Ragged top-hits policy: build-ragged-top-hits is planned for ragged layout when post.top_hits=true.
- Ragged overview policy: overview.html is excluded from the documented Ragged Store envelope,
  so post.overview=true is rejected for observed and reference-completed Ragged releases.
- Negative assertions:
  - no dense-root top-hits command is planned for hybrid releases.
  - no dense-root top-hits command is planned for ragged releases.
  - no rho command is planned for non-dense layouts.
- Pass-through of unknown build.options keys verbatim without interpretation:
  - Exact preservation of keys (no underscore conversion, no semantic stripping of no- prefix).
  - Uniform --no-<key> for False booleans.
  - List-valued option repetition.
  - Generic --variant-reference option flow from build.options with zero special handling.
- Optional variant-reference pre-build stage (#145/#147): supported-command and
  destination-match validation, ordering before the build step, the artifact path
  among the build step's inputs, verbatim extract options, and planner purity.
- One Store Release identity: observed builds receive the `OGS-` id as both
  --store-id and --release-id, without reading Store Family.
- Dense-only rho enforcement (forbidden on Hybrid and other non-Dense layouts).
- Shared post-step builder mechanism parameterised by each subcommand's CommandSpec.
- Command table keyed on the opengwasdb subcommand, with (layout, completion_state)
  validated as a supported pair that selects the default subcommand.
- Real pinned CLI validation for every planned step argv.
- Pure function execution with tripwire proof for Path.stat, Path.exists, Path.is_file, etc.
"""

from __future__ import annotations

import builtins
import hashlib
import importlib.resources
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import typer.main
import yaml
from opengwasdb.cli import main as opengwasdb_cli

REPO_ROOT = Path(__file__).resolve().parents[2]

from ogstores import paths
from ogstores.bundle import Bundle, check as check_bundle, load
from ogstores.plan import (
    COMMANDS,
    DEFAULT_COMMANDS,
    OBSERVED_VIEW_CHECK_COMMAND,
    POST_DEFAULTS,
    RAGGED_SSF_COMMAND,
    IndexedSubsetDeclaration,
    Step,
    indexed_subset_declarations,
    plan,
    render_options,
)

n_checks = 0

#: The early registered bundles the committed-recipe checks walk, less the
#: retired ids: OGS-00010 retired when OGS-00009 came to complete its own Store
#: (#312, ADR 0037).
EARLY_REGISTERED: tuple[str, ...] = tuple(
    store_id for store_id in (f"OGS-{i:05d}" for i in range(1, 11)) if store_id not in paths.RETIRED_STORE_IDS
)


def record_check() -> None:
    global n_checks
    n_checks += 1


#: The Reference-Completed Build Recipes of #566's priority Stores, byte for byte
#: as `main` held them before #602 (7a613fd3). #566's stage 1 replaced each with
#: its 0.4.0 Observed-Only build (no `complete` block, HM3 subset, Rho, Top Hits
#: or Clumps), and #602 made those builds the served Releases. The plan rules
#: these recipes exercised -- single-id completion, the sibling panels, Top Hits,
#: Rho, Clumps and the completion's worker count -- still hold, and #601 declares
#: them again, so the tests of those rules plan the frozen recipes (`load_030`),
#: with their goldens unchanged, and `TestPlanStage1ObservedOnly` plans the
#: committed 0.4.0 ones.
RECIPES_030: Path = REPO_ROOT / "tests" / "plan" / "fixtures" / "reference-completed-0.3.0"
STAGE1_PRIORITY: tuple[str, ...] = tuple(sorted(path.name.split(".")[0] for path in RECIPES_030.glob("OGS-*.build.yaml")))


def load_030(store_id: str) -> Bundle:
    """The committed bundle with its frozen 0.3.0 Reference-Completed Build Recipe (`RECIPES_030`).

    A 0.3.0 recipe predates #618 and binds no `not_imputed` table, so the bundle it stands in for
    carries none, whatever the committed bundle now carries."""
    committed = load(store_id)
    build = yaml.safe_load((RECIPES_030 / f"{store_id}.build.yaml").read_text(encoding="utf-8"))
    return replace(committed, build=build, not_imputed_path=None)


def without_indexed_subsets(build: dict) -> dict:
    """Strip #211's declared subsets to isolate pre-migration post-step behaviour."""
    return {key: value for key, value in build.items() if key != "indexed_subsets"}


def assert_steps_match_golden(
    test_case: unittest.TestCase,
    actual_steps: list[Step],
    golden_path: Path,
) -> None:
    """Helper to assert that actual_steps match an external JSON golden fixture exactly."""
    test_case.assertTrue(golden_path.is_file(), f"Golden file {golden_path} must exist")
    with open(golden_path, "r", encoding="utf-8") as f:
        golden_raw = json.load(f)

    # A single-id release's completion-phase Steps also carry their phase and
    # the argument that names the published Store (ADR 0037); every other
    # golden omits both and takes the Step defaults.
    expected_steps = [
        Step(
            name=item["name"],
            argv=item["argv"],
            inputs=[Path(p) for p in item["inputs"]],
            outputs=[Path(p) for p in item["outputs"]],
            **{key: item[key] for key in ("phase", "published_store_arg") if key in item},
        )
        for item in golden_raw
    ]

    record_check()
    test_case.assertEqual(len(actual_steps), len(expected_steps))

    for idx, (actual, expected) in enumerate(zip(actual_steps, expected_steps)):
        record_check()
        test_case.assertEqual(
            actual.name,
            expected.name,
            f"Step {idx} name mismatch: {actual.name} != {expected.name}",
        )
        test_case.assertEqual(
            actual.argv,
            expected.argv,
            f"Step {idx} ({actual.name}) argv mismatch:\nActual:   {actual.argv}\nExpected: {expected.argv}",
        )
        test_case.assertEqual(
            actual.inputs,
            expected.inputs,
            f"Step {idx} ({actual.name}) inputs mismatch:\nActual:   {actual.inputs}\nExpected: {expected.inputs}",
        )
        test_case.assertEqual(
            actual.outputs,
            expected.outputs,
            f"Step {idx} ({actual.name}) outputs mismatch:\nActual:   {actual.outputs}\nExpected: {expected.outputs}",
        )
        test_case.assertEqual(actual, expected)


def cli_takes_option(command_name: str, flag: str) -> bool:
    """Whether the pinned `opengwasdb` CLI's `command_name` declares `--<flag>`."""
    click_group = typer.main.get_command(opengwasdb_cli.app)
    command = click_group.commands.get(command_name)
    if command is None:
        return False
    return any(f"--{flag}" in getattr(param, "opts", ()) for param in command.params)


def validate_step_argv_against_cli(test_case: unittest.TestCase, step: Step) -> None:
    """Validate that step.argv parses against the real pinned opengwasdb Click/Typer CLI."""
    click_group = typer.main.get_command(opengwasdb_cli.app)
    test_case.assertGreaterEqual(len(step.argv), 2, "argv must contain at least ['opengwasdb', <cmd>]")
    test_case.assertEqual(step.argv[0], "opengwasdb")

    cmd_name = step.argv[1]
    cmd_args = step.argv[2:]

    test_case.assertIn(
        cmd_name,
        click_group.commands,
        f"Command {cmd_name!r} not found in active opengwasdb CLI",
    )
    cmd = click_group.commands[cmd_name]
    try:
        ctx = cmd.make_context(cmd_name, list(cmd_args))
        record_check()
        test_case.assertIsNotNone(ctx)
    except Exception as exc:
        test_case.fail(
            f"Failed to parse argv for step {step.name!r} ({cmd_name}) against CLI:\n"
            f"Argv: {step.argv}\n"
            f"Error: {exc}"
        )


def argv_with_absent_host_inputs_stubbed(step: Step, stub_dir: Path) -> tuple[Step, list[str]]:
    """`step` with each absent input the pinned CLI requires to exist replaced by an empty stub.

    `validate_step_argv_against_cli` checks option names, arity and types
    against the pinned CLI. Click also checks that a `Path(exists=True)` option
    names an existing file, and CI has none of `/data/opengwasdb` (OGS-00027's
    `--sample-size-table`, for example). Only those options' values are
    swapped, and only when absent on this host; every other argument is parsed
    as planned. Whether the host data exists is the dry run's and the build's
    check, not this one's. Returns the step and the original paths stubbed.
    """
    # Typer 0.27 vendors click (`typer.models.TyperPath`), so the path type is
    # recognised by its `exists` flag rather than by a click class.
    command = typer.main.get_command(opengwasdb_cli.app).commands[step.argv[1]]
    must_exist = {
        opt
        for param in command.params
        if getattr(param.type, "exists", False) is True
        for opt in getattr(param, "opts", ())
    }
    argv = list(step.argv)
    stubbed: list[str] = []
    for i in range(2, len(argv) - 1):
        if argv[i] in must_exist and not Path(argv[i + 1]).exists():
            stub = stub_dir / f"{len(stubbed)}-{Path(argv[i + 1]).name}"
            stub.touch()
            stubbed.append(argv[i + 1])
            argv[i + 1] = str(stub)
    return replace(step, argv=argv), stubbed


# The completion phase OGS-00001 plans since #514: it completes its own Store
# (ADR 0037) rather than leaving OGS-00002 to complete it.
COMPLETION_STEPS_00001 = ("complete", "completion-validate", "completion-observed-view-check")
# Early-registered bundles that declare `post.rho: true`: OGS-00003's Dense Store
# since #514. OGS-00009 declared it from #530 until #602: its committed recipe is
# now #566's 0.4.0 Observed-Only build, and #601 declares Rho again.
RHO_BUNDLES = frozenset({"OGS-00003"})
# No committed early-registered recipe declares `post.clumps` since #602. OGS-00006
# and OGS-00009 did from #530 until #602 (epic #520); their 0.4.0 Observed-Only
# recipes declare no Clumps until #601, so the Clumps rule is held on their frozen
# 0.3.0 recipes (`load_030`): Rho with them for OGS-00009.
FROZEN_030_CLUMP_BUNDLES = frozenset({"OGS-00006", "OGS-00009"})
FROZEN_030_RHO_BUNDLES = frozenset({"OGS-00009"})


def without_ld_stores(argv: list[str]) -> list[str]:
    """`argv` without its trailing `--ld-store ANCESTRY=PATH` pairs (a validate step that follows `post.clumps`)."""
    argv = list(argv)
    while len(argv) >= 2 and argv[-2] == "--ld-store":
        del argv[-2:]
    return argv


class TestPlanDense(unittest.TestCase):
    """Test suite for plan() focusing on Dense observed-only layout (OGS-00003)."""

    def setUp(self) -> None:
        self.bundle_00003 = load("OGS-00003")
        self.golden_path = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00003.json"

    def test_ogs_00003_golden_steps(self) -> None:
        """OGS-00003 produces exact golden Steps matching tests/plan/golden/OGS-00003.json."""
        actual_steps = plan(self.bundle_00003)
        assert_steps_match_golden(self, actual_steps, self.golden_path)

    def test_dense_argv_validation_against_real_cli(self) -> None:
        """Every argv produced for OGS-00003 parses against the real pinned opengwasdb CLI."""
        steps = plan(self.bundle_00003)
        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_render_options_passthrough_and_preservation(self) -> None:
        """render_options() preserves option keys verbatim and handles booleans uniformly."""
        options = {
            "source-reader-capability": "opengwasdb.finngen-r13",
            "source-assembly": "hg38",
            "n-workers": 16,
            "chunk-variants": 5000,
            "min-cor": 0.85,
            "allow-unverified-eaf": True,
            "overwrite": False,
            # Unknown key with underscore preserved
            "custom_underscore_flag": "custom_val",
            # Unknown boolean with underscore
            "custom_bool_flag": False,
            # Existing no- prefix with True
            "no-overwrite": True,
            # Existing no- prefix with False -> uniform --no-no-overwrite (no semantic stripping)
            "no-something": False,
            # Integer and float scalar values
            "opaque-int": 100,
            "opaque-float": 0.123,
        }
        rendered = render_options(options)
        expected = [
            "--source-reader-capability",
            "opengwasdb.finngen-r13",
            "--source-assembly",
            "hg38",
            "--n-workers",
            "16",
            "--chunk-variants",
            "5000",
            "--min-cor",
            "0.85",
            "--allow-unverified-eaf",
            "--no-overwrite",
            "--custom_underscore_flag",
            "custom_val",
            "--no-custom_bool_flag",
            "--no-overwrite",
            "--no-no-something",
            "--opaque-int",
            "100",
            "--opaque-float",
            "0.123",
        ]
        record_check()
        self.assertEqual(rendered, expected)

    def test_render_options_list_valued(self) -> None:
        """render_options() repeats the flag for each item in list/tuple-valued options."""
        options = {
            "filter": ["maf>0.01", "info>0.8"],
            "chrom": (1, 2, 22),
            "single": "val",
        }
        rendered = render_options(options)
        expected = [
            "--filter",
            "maf>0.01",
            "--filter",
            "info>0.8",
            "--chrom",
            "1",
            "--chrom",
            "2",
            "--chrom",
            "22",
            "--single",
            "val",
        ]
        record_check()
        self.assertEqual(rendered, expected)

    def test_render_options_empty_and_none(self) -> None:
        """render_options handles None, empty dicts, and None values."""
        record_check()
        self.assertEqual(render_options(None), [])
        record_check()
        self.assertEqual(render_options({}), [])
        record_check()
        self.assertEqual(render_options({"skipped": None, "active": "yes"}), ["--active", "yes"])

    def test_identity_flags_composition(self) -> None:
        """Both identity flags use store_id; planning does not require Store Family."""
        synthetic_bundle = Bundle(
            store_id="OGS-00099",
            root=Path("stores/OGS-00099"),
            release={
                "store_id": "OGS-00099",
                "label": "test-label",
                "association_coverage": "gwas",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00099",
                "layout": "dense",
                "completion_state": "observed_only",
                "build": {
                    "command": "build-dense-vcf",
                    "options": {"n-workers": 4},
                },
                "post": {"top_hits": False, "rho": False, "overview": False, "validate": False},
            },
            analyses_path=Path("stores/OGS-00099/analyses.tsv"),
        )
        steps = plan(synthetic_bundle, artifact_root="/custom/artifact/root")
        record_check()
        self.assertEqual(len(steps), 1)
        build_step = steps[0]
        self.assertEqual(build_step.name, "build")
        self.assertIn("--store-id", build_step.argv)
        self.assertIn("--release-id", build_step.argv)
        self.assertIn("OGS-00099", build_step.argv)

        idx_store = build_step.argv.index("--store-id")
        self.assertEqual(build_step.argv[idx_store + 1], "OGS-00099")
        idx_rel = build_step.argv.index("--release-id")
        self.assertEqual(build_step.argv[idx_rel + 1], "OGS-00099")

        # Check custom artifact root propagation
        record_check()
        self.assertEqual(
            build_step.outputs, [Path("/custom/artifact/root/OGS-00099/store.opengwasdb")]
        )

    def test_dense_rho_enabled_order(self) -> None:
        """When rho is enabled on Dense, build-dense-rho follows the build (which wrote the Top-Hit Index, #357) and precedes overview."""
        bundle_with_rho = Bundle(
            store_id="OGS-00003",
            root=Path("stores/OGS-00003"),
            release=self.bundle_00003.release,
            build={
                **without_indexed_subsets(self.bundle_00003.build),
                "post": {
                    "top_hits": True,
                    "rho": True,
                    "overview": True,
                    "validate": True,
                },
            },
            analyses_path=self.bundle_00003.analyses_path,
        )
        steps = plan(bundle_with_rho)
        record_check()
        self.assertEqual([s.name for s in steps], ["build", "rho", "overview", "validate"])
        store_p = Path("/data/opengwasdb/stores-0.4.0/OGS-00003/store.opengwasdb")
        record_check()
        self.assertEqual(
            steps[1],
            Step(
                name="rho",
                argv=["opengwasdb", "build-dense-rho", str(store_p)],
                inputs=[store_p],
                outputs=[store_p],
            ),
        )

    def _clumps_bundle(self, post: dict) -> Bundle:
        return Bundle(
            store_id="OGS-00003",
            root=Path("stores/OGS-00003"),
            release=self.bundle_00003.release,
            build={**without_indexed_subsets(self.bundle_00003.build), "post": post},
            analyses_path=self.bundle_00003.analyses_path,
        )

    def test_clumps_planned_after_rho_with_ld_stores_and_validated(self) -> None:
        """`post.clumps` plans `clump` after top-hits and rho, as `rho` is planned (#526); validate gets the same --ld-store pairs."""
        bundle = self._clumps_bundle(
            {
                "top_hits": True,
                "rho": True,
                "clumps": True,
                "ld_stores": {"EUR": "/ld/EUR", "AFR": "/ld/AFR"},
                "overview": True,
                "validate": True,
            }
        )
        steps = plan(bundle)
        record_check()
        self.assertEqual([s.name for s in steps], ["build", "rho", "clump", "overview", "validate"])
        store_p = Path("/data/opengwasdb/stores-0.4.0/OGS-00003/store.opengwasdb")
        pairs = ["--ld-store", "AFR=/ld/AFR", "--ld-store", "EUR=/ld/EUR"]
        record_check()
        self.assertEqual(
            steps[2],
            Step(
                name="clump",
                argv=["opengwasdb", "clump", str(store_p), *pairs],
                # Each LD Store is an input (#627); a pre-CPRA recipe still schedules on none.
                inputs=[store_p, Path("/ld/AFR"), Path("/ld/EUR")],
                outputs=[store_p],
            ),
        )
        record_check()
        self.assertEqual(steps[4].argv[:5], ["opengwasdb", "validate", str(store_p), "--format", "json"])
        self.assertEqual(steps[4].argv[-4:], pairs)

    def test_clumps_without_ld_store_mapping_refused(self) -> None:
        """A recipe declaring `post.clumps` with no LD Store mapping is refused at planning, naming it."""
        for post in (
            {"clumps": True, "validate": True},
            {"clumps": True, "ld_stores": {}, "validate": True},
        ):
            with self.assertRaises(ValueError) as ctx:
                plan(self._clumps_bundle(post))
            record_check()
            self.assertIn("post.clumps", str(ctx.exception))
            self.assertIn("ld_stores", str(ctx.exception))

    def test_ld_stores_without_clumps_is_inert(self) -> None:
        """A declared mapping with clumps off plans no clump step and no --ld-store on validate."""
        steps = plan(self._clumps_bundle({"clumps": False, "ld_stores": {"EUR": "/ld/EUR"}, "validate": True}))
        record_check()
        self.assertNotIn("clump", [s.name for s in steps])
        self.assertNotIn("--ld-store", steps[-1].argv)

    def test_post_flags_selective_toggle(self) -> None:
        """Individual post flags toggle corresponding steps on and off."""
        bundle_val_only = Bundle(
            store_id="OGS-00003",
            root=Path("stores/OGS-00003"),
            release=self.bundle_00003.release,
            build={
                **without_indexed_subsets(self.bundle_00003.build),
                "post": {
                    "top_hits": False,
                    "rho": False,
                    "overview": False,
                    "validate": True,
                },
            },
            analyses_path=self.bundle_00003.analyses_path,
        )
        steps = plan(bundle_val_only)
        record_check()
        self.assertEqual([s.name for s in steps], ["build", "validate"])

    def test_validate_step_asks_for_the_machine_readable_verdict(self) -> None:
        """The validate step requests `--format json`, the verdict `register` reads (#195, opengwasdb#175)."""
        steps = plan(self.bundle_00003)
        store_p = Path("/data/opengwasdb/stores-0.4.0/OGS-00003/store.opengwasdb")
        record_check()
        self.assertEqual(
            steps[-1],
            Step(
                name="validate",
                argv=["opengwasdb", "validate", str(store_p), "--format", "json", "--n-workers", "10"],
                inputs=[store_p],
                outputs=[],
            ),
        )

    def test_dispatch_table_keying(self) -> None:
        """All 6 (layout, completion_state) pairs are supported and plan successfully."""
        # Every valid combination resolves to a configured default subcommand
        expected_keys = [
            ("dense", "observed_only"),
            ("hybrid", "observed_only"),
            ("ragged", "observed_only"),
            ("dense", "reference_completed"),
            ("hybrid", "reference_completed"),
            ("ragged", "reference_completed"),
        ]
        for key in expected_keys:
            record_check()
            self.assertIn(key, DEFAULT_COMMANDS)
            self.assertIn(DEFAULT_COMMANDS[key], COMMANDS)

        # Calling with unconfigured combination raises NotImplementedError
        unsupported_bundle = Bundle(
            store_id="OGS-00003",
            root=Path("stores/OGS-00003"),
            release={"store_id": "OGS-00003", "family": "finngen-r13"},
            build={
                "store_id": "OGS-00003",
                "layout": "dense",
                "completion_state": "unknown_state",
                "build": {"command": "build-dense-vcf"},
                "post": {},
            },
            analyses_path=Path("stores/OGS-00003/analyses.tsv"),
        )
        with self.assertRaises(NotImplementedError) as ctx:
            plan(unsupported_bundle)
        record_check()
        self.assertIn("('dense', 'unknown_state')", str(ctx.exception))

    def test_pure_function_no_io_and_tripwire_proof(self) -> None:
        """plan() performs no file or network I/O; prove tripwires catch any violations."""

        def forbidden_io(*args, **kwargs):
            raise AssertionError(f"Forbidden I/O called with args={args}, kwargs={kwargs}")

        # 1. Guard all filesystem inspection methods during plan()
        with mock.patch("builtins.open", side_effect=forbidden_io):
            with mock.patch.object(Path, "open", side_effect=forbidden_io):
                with mock.patch.object(Path, "exists", side_effect=forbidden_io):
                    with mock.patch.object(Path, "is_file", side_effect=forbidden_io):
                        with mock.patch.object(Path, "is_dir", side_effect=forbidden_io):
                            with mock.patch.object(Path, "stat", side_effect=forbidden_io):
                                with mock.patch("os.path.exists", side_effect=forbidden_io):
                                    with mock.patch("os.stat", side_effect=forbidden_io):
                                        steps1 = plan(self.bundle_00003)
                                        steps2 = plan(self.bundle_00003)
                                        record_check()
                                        self.assertEqual(steps1, steps2)

        # 2. Prove each tripwire actively catches calls when they occur
        with mock.patch("builtins.open", side_effect=forbidden_io):
            with self.assertRaises(AssertionError):
                open("/tmp/forbidden_test", "r")
            record_check()

        with mock.patch.object(Path, "exists", side_effect=forbidden_io):
            with self.assertRaises(AssertionError):
                Path("/tmp/forbidden_test").exists()
            record_check()

        with mock.patch.object(Path, "is_file", side_effect=forbidden_io):
            with self.assertRaises(AssertionError):
                Path("/tmp/forbidden_test").is_file()
            record_check()

        with mock.patch.object(Path, "is_dir", side_effect=forbidden_io):
            with self.assertRaises(AssertionError):
                Path("/tmp/forbidden_test").is_dir()
            record_check()

        with mock.patch.object(Path, "stat", side_effect=forbidden_io):
            with self.assertRaises(AssertionError):
                Path("/tmp/forbidden_test").stat()
            record_check()

    def test_override_artifact_root_parameter(self) -> None:
        """Passing explicit artifact_root to plan() overrides the built-in default."""
        steps = plan(self.bundle_00003, artifact_root="/temporary/scratch/root")
        expected_store_p = Path("/temporary/scratch/root/OGS-00003/store.opengwasdb")
        record_check()
        self.assertEqual(steps[0].outputs, [expected_store_p])
        self.assertEqual(steps[0].argv[3], str(expected_store_p))
        self.assertEqual(steps[1].argv[2], str(expected_store_p))


class TestPlanHybrid(unittest.TestCase):
    """Test suite for plan() focusing on Hybrid observed-only layout (OGS-00004 and OGS-00005)."""

    def setUp(self) -> None:
        self.bundle_00004 = load("OGS-00004")
        self.bundle_00005 = load("OGS-00005")
        self.golden_path_00004 = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00004.json"
        self.golden_path_00005 = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00005.json"

    def test_ogs_00004_golden_steps(self) -> None:
        """OGS-00004 produces exact golden Steps matching tests/plan/golden/OGS-00004.json."""
        actual_steps = plan(self.bundle_00004)
        assert_steps_match_golden(self, actual_steps, self.golden_path_00004)

    def test_ogs_00005_golden_steps(self) -> None:
        """OGS-00005 produces exact golden Steps matching tests/plan/golden/OGS-00005.json."""
        actual_steps = plan(self.bundle_00005)
        assert_steps_match_golden(self, actual_steps, self.golden_path_00005)

    def test_no_dense_root_top_hits_command_planned(self) -> None:
        """Negative assertion: no dense-root top-hits command is planned for hybrid releases."""
        for bundle in (self.bundle_00004, self.bundle_00005):
            steps = plan(bundle)
            step_names = [s.name for s in steps]
            record_check()
            self.assertNotIn("top-hits", step_names, f"{bundle.store_id} should not plan a top-hits step")
            for step in steps:
                record_check()
                self.assertNotIn("build-dense-top-hits", step.argv)
                self.assertNotIn("build-ragged-top-hits", step.argv)

    def test_hybrid_argv_validation_against_real_cli(self) -> None:
        """Every argv produced for OGS-00004 and OGS-00005 parses against the real pinned CLI."""
        for bundle in (self.bundle_00004, self.bundle_00005):
            steps = plan(bundle)
            for step in steps:
                validate_step_argv_against_cli(self, step)

    def test_variant_reference_flows_generically(self) -> None:
        """--variant-reference flows generically from build.options with zero special handling."""
        synthetic_bundle = Bundle(
            store_id="OGS-00094",
            root=Path("stores/OGS-00094"),
            release={
                "store_id": "OGS-00094",
                "family": "custom-hybrid-family",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00094",
                "layout": "hybrid",
                "completion_state": "observed_only",
                "build": {
                    "command": "build-hybrid",
                    "options": {
                        "variant-reference": "/custom/path/to/panel_alids.txt",
                        "source-reader-capability": "opengwasdb.gwas-ssf",
                        "source-assembly": "hg38",
                        "chunk-variants": 2000,
                        "allow-unverified-eaf": True,
                    },
                },
                "post": {"top_hits": False, "rho": False, "overview": True, "validate": True},
            },
            analyses_path=Path("stores/OGS-00094/analyses.tsv"),
        )
        steps = plan(synthetic_bundle)
        build_step = steps[0]
        record_check()
        self.assertIn("--variant-reference", build_step.argv)
        idx = build_step.argv.index("--variant-reference")
        self.assertEqual(build_step.argv[idx + 1], "/custom/path/to/panel_alids.txt")

        # Verify against CLI parser too
        validate_step_argv_against_cli(self, build_step)

    def test_hybrid_top_hits_post_step_rejected(self) -> None:
        """Configuring top_hits: true on a Hybrid layout raises ValueError (built inline by build-hybrid)."""
        bundle_invalid_top_hits = Bundle(
            store_id="OGS-00004",
            root=Path("stores/OGS-00004"),
            release=self.bundle_00004.release,
            build={
                **self.bundle_00004.build,
                "post": {
                    "top_hits": True,
                    "rho": False,
                    "overview": True,
                    "validate": True,
                },
            },
            analyses_path=self.bundle_00004.analyses_path,
        )
        with self.assertRaises(ValueError) as ctx:
            plan(bundle_invalid_top_hits)
        record_check()
        self.assertIn("top_hits post-processing is not supported or built inline for hybrid layout", str(ctx.exception))

    def test_hybrid_rho_planned(self) -> None:
        """rho: true on a Hybrid plans build-dense-rho on the Store, after build (#529)."""
        bundle_rho = Bundle(
            store_id="OGS-00004",
            root=Path("stores/OGS-00004"),
            release=self.bundle_00004.release,
            build={
                **without_indexed_subsets(self.bundle_00004.build),
                "post": {"top_hits": False, "rho": True, "overview": False, "validate": True},
            },
            analyses_path=self.bundle_00004.analyses_path,
        )
        steps = plan(bundle_rho)
        record_check()
        self.assertEqual([s.name for s in steps], ["build", "rho", "validate"])
        self.assertEqual(steps[1].argv[:2], ["opengwasdb", "build-dense-rho"])
        self.assertEqual(steps[1].argv[2], str(steps[0].outputs[0]))

    def test_hybrid_post_flags_selective_toggle(self) -> None:
        """Individual post flags toggle corresponding steps for hybrid layout."""
        bundle_val_only = Bundle(
            store_id="OGS-00004",
            root=Path("stores/OGS-00004"),
            release=self.bundle_00004.release,
            build={
                **without_indexed_subsets(self.bundle_00004.build),
                "post": {
                    "top_hits": False,
                    "rho": False,
                    "overview": False,
                    "validate": True,
                },
            },
            analyses_path=self.bundle_00004.analyses_path,
        )
        steps = plan(bundle_val_only)
        record_check()
        self.assertEqual([s.name for s in steps], ["build", "validate"])

    def test_hybrid_override_artifact_root(self) -> None:
        """Passing explicit artifact_root to plan() overrides the built-in default for hybrid."""
        steps = plan(self.bundle_00004, artifact_root="/temporary/scratch/root")
        expected_store_p = Path("/temporary/scratch/root/OGS-00004/store.opengwasdb")
        record_check()
        self.assertEqual(steps[0].outputs, [expected_store_p])
        self.assertEqual(steps[0].argv[3], str(expected_store_p))
        self.assertEqual(steps[1].argv[2], str(expected_store_p))
        self.assertEqual(steps[2].argv[2], str(expected_store_p))

    def test_hybrid_pure_function_no_io_and_tripwires(self) -> None:
        """plan() on hybrid performs no file or network I/O; tripwires guard calls."""

        def forbidden_io(*args, **kwargs):
            raise AssertionError(f"Forbidden I/O called with args={args}, kwargs={kwargs}")

        with mock.patch("builtins.open", side_effect=forbidden_io):
            with mock.patch.object(Path, "open", side_effect=forbidden_io):
                with mock.patch.object(Path, "exists", side_effect=forbidden_io):
                    with mock.patch.object(Path, "is_file", side_effect=forbidden_io):
                        with mock.patch.object(Path, "is_dir", side_effect=forbidden_io):
                            with mock.patch.object(Path, "stat", side_effect=forbidden_io):
                                with mock.patch("os.path.exists", side_effect=forbidden_io):
                                    with mock.patch("os.stat", side_effect=forbidden_io):
                                        steps4_a = plan(self.bundle_00004)
                                        steps4_b = plan(self.bundle_00004)
                                        steps5_a = plan(self.bundle_00005)
                                        steps5_b = plan(self.bundle_00005)
                                        record_check()
                                        self.assertEqual(steps4_a, steps4_b)
                                        record_check()
                                        self.assertEqual(steps5_a, steps5_b)


def build_phase_bundle(bundle: Bundle) -> Bundle:
    """`bundle` as its own build phase plans it: no completion-phase post keys or subsets (ADR 0037, #606)."""
    from ogstores.plan import COMPLETION_PHASE_POST_KEYS, INDEXED_SUBSETS_KEY

    build = {key: value for key, value in bundle.build.items() if key != INDEXED_SUBSETS_KEY}
    build["post"] = {k: v for k, v in (build.get("post") or {}).items() if k not in COMPLETION_PHASE_POST_KEYS}
    return replace(bundle, build=build)


def observed_only(store_id: str) -> Bundle:
    """A bundle as it was before it declared completion: same recipe, no `complete` block.

    OGS-00006 declared its completion (#224), but its Store was built and
    published by this plan, and the Ragged SSF tests below are about that build.
    It is the frozen 0.3.0 recipe (`load_030`): the committed one is #566's
    0.4.0 Observed-Only build, which plans no Top Hits or Clumps.
    """
    amended = load_030(store_id) if store_id in STAGE1_PRIORITY else load(store_id)
    build = {key: value for key, value in amended.build.items() if key != "complete"}
    build["completion_state"] = "observed_only"
    return Bundle(
        store_id=amended.store_id,
        root=amended.root,
        release=amended.release,
        build=build,
        analyses_path=amended.analyses_path,
        # The same bundle, so it carries the same recorded regions: the build
        # phase is planned from the bundle, and #459 gives it `--regions`.
        sparse_regions_path=amended.sparse_regions_path,
        sparse_regions_defect=amended.sparse_regions_defect,
    )


class TestPlanRagged(unittest.TestCase):
    """Test suite for plan() focusing on Ragged layout (BESD OGS-00001 and SSF OGS-00006, OGS-00007)."""

    def setUp(self) -> None:
        self.bundle_00001 = load("OGS-00001")
        self.bundle_00006 = observed_only("OGS-00006")
        self.bundle_00007 = load("OGS-00007")
        self.golden_path_00001 = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00001.json"
        self.golden_path_00006 = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00006.json"
        self.golden_path_00007 = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00007.json"

    def test_ogs_00001_golden_steps(self) -> None:
        """OGS-00001 (BESD) produces exact golden Steps matching tests/plan/golden/OGS-00001.json."""
        actual_steps = plan(self.bundle_00001)
        assert_steps_match_golden(self, actual_steps, self.golden_path_00001)

    def test_ogs_00006_golden_steps(self) -> None:
        """OGS-00006 (SSF) produces exact golden Steps matching tests/plan/golden/OGS-00006.json."""
        actual_steps = plan(self.bundle_00006)
        assert_steps_match_golden(self, actual_steps, self.golden_path_00006)

    def test_ogs_00007_golden_steps(self) -> None:
        """OGS-00007 (SSF) produces exact golden Steps matching tests/plan/golden/OGS-00007.json."""
        actual_steps = plan(self.bundle_00007)
        assert_steps_match_golden(self, actual_steps, self.golden_path_00007)

    def test_ragged_argv_validation_against_real_cli(self) -> None:
        """Every argv produced for OGS-00001, OGS-00006, and OGS-00007 parses against real CLI."""
        for bundle in (self.bundle_00001, self.bundle_00006, self.bundle_00007):
            steps = plan(bundle)
            for step in steps:
                validate_step_argv_against_cli(self, step)

    def test_ragged_ssf_top_hits_step_planned(self) -> None:
        """Ragged SSF observed-only with top_hits: true plans build-ragged-top-hits."""
        for bundle in (self.bundle_00006, self.bundle_00007):
            steps = plan(bundle)
            step_names = [s.name for s in steps]
            record_check()
            self.assertIn("top-hits", step_names)
            top_hit_step = next(s for s in steps if s.name == "top-hits")
            self.assertEqual(
                top_hit_step.argv,
                ["opengwasdb", "build-ragged-top-hits", str(paths.store_path(bundle.store_id))],
            )
            # Negative assertions: no dense top-hits, no rho command
            for s in steps:
                record_check()
                self.assertNotIn("build-dense-top-hits", s.argv)
                self.assertNotIn("build-dense-rho", s.argv)

    def test_ragged_besd_top_hits_rejected(self) -> None:
        """Configuring top_hits: true on a Ragged BESD layout raises ValueError (built inline)."""
        bundle_invalid_top_hits = Bundle(
            store_id=self.bundle_00001.store_id,
            root=self.bundle_00001.root,
            release=self.bundle_00001.release,
            build={
                **self.bundle_00001.build,
                "post": {
                    "top_hits": True,
                    "rho": False,
                    "overview": True,
                    "validate": True,
                },
            },
            analyses_path=self.bundle_00001.analyses_path,
        )
        with self.assertRaises(ValueError) as ctx:
            plan(bundle_invalid_top_hits)
        record_check()
        self.assertIn(
            "top_hits post-processing is not supported or built inline for ragged-besd layout",
            str(ctx.exception),
        )

    def test_ragged_rho_rejected(self) -> None:
        """Configuring rho: true on a Ragged layout raises ValueError (rho is Dense only)."""
        for bundle, expected_layout_name in (
            (self.bundle_00001, "ragged-besd"),
            (self.bundle_00006, "ragged-ssf"),
        ):
            bundle_invalid_rho = Bundle(
                store_id=bundle.store_id,
                root=bundle.root,
                release=bundle.release,
                build={
                    **bundle.build,
                    "post": {
                        "top_hits": False,
                        "rho": True,
                        "overview": False,
                        "validate": True,
                    },
                },
                analyses_path=bundle.analyses_path,
            )
            with self.assertRaises(ValueError) as ctx:
                plan(bundle_invalid_rho)
            record_check()
            self.assertIn(
                "rho post-processing is valid only for dense and hybrid layouts, not the ragged layout (",
                str(ctx.exception),
            )

    def test_ragged_overview_rejected(self) -> None:
        """Ragged's documented Store envelope excludes overview.html."""
        for bundle, expected_layout_name in (
            (self.bundle_00001, "ragged-besd"),
            (self.bundle_00006, "ragged-ssf"),
        ):
            invalid = Bundle(
                store_id=bundle.store_id,
                root=bundle.root,
                release=bundle.release,
                build={
                    **bundle.build,
                    "post": {
                        **(bundle.build.get("post") or {}),
                        "overview": True,
                    },
                },
                analyses_path=bundle.analyses_path,
            )
            with self.assertRaises(ValueError) as ctx:
                plan(invalid)
            record_check()
            self.assertIn(
                f"overview post-processing is not supported for {expected_layout_name} layout",
                str(ctx.exception),
            )

    def test_ragged_post_flags_selective_toggle(self) -> None:
        """Individual post flags toggle corresponding steps for ragged layout."""
        for bundle in (self.bundle_00001, self.bundle_00006):
            bundle_val_only = Bundle(
                store_id=bundle.store_id,
                root=bundle.root,
                release=bundle.release,
                build={
                    **bundle.build,
                    "post": {
                        "top_hits": False,
                        "rho": False,
                        "overview": False,
                        "validate": True,
                    },
                },
                analyses_path=bundle.analyses_path,
            )
            steps = plan(bundle_val_only)
            record_check()
            # OGS-00001 completes its own Store since #514, so its plan carries the completion phase.
            expected = ["build", "validate"] + (list(COMPLETION_STEPS_00001) if bundle.store_id == "OGS-00001" else [])
            self.assertEqual([s.name for s in steps], expected)

    def test_ragged_override_artifact_root(self) -> None:
        """Passing explicit artifact_root to plan() overrides the built-in default for ragged."""
        # Test SSF override
        steps_ssf = plan(self.bundle_00006, artifact_root="/temporary/scratch/root")
        expected_store_p_6 = Path("/temporary/scratch/root/OGS-00006/store.opengwasdb")
        expected_source_p_6 = Path("/temporary/scratch/root/OGS-00006/source")
        record_check()
        self.assertEqual(steps_ssf[0].outputs, [expected_store_p_6])
        self.assertEqual(steps_ssf[0].argv[3], str(expected_source_p_6))
        self.assertEqual(steps_ssf[0].argv[4], str(expected_store_p_6))
        self.assertEqual(steps_ssf[1].argv[2], str(expected_store_p_6))
        self.assertEqual(steps_ssf[2].argv[2], str(expected_store_p_6))

        # Test BESD override: artifact_root moves outputs, but the BESD source
        # prefix is the bundle-recorded fixed input, not an artifact-root path.
        steps_besd = plan(self.bundle_00001, artifact_root="/temporary/scratch/root")
        expected_store_p_1 = Path("/temporary/scratch/root/OGS-00001/store.opengwasdb")
        expected_prefix_1 = Path(
            self.bundle_00001.release["source_snapshot"]["besd_prefix"]
        )
        record_check()
        self.assertEqual(expected_prefix_1, Path("/data/opengwasdb/raw/eqtlgen/pilot-10"))
        self.assertEqual(steps_besd[0].outputs, [expected_store_p_1])
        self.assertEqual(steps_besd[0].argv[2], str(expected_prefix_1))
        self.assertEqual(steps_besd[0].argv[3], str(expected_store_p_1))
        self.assertEqual(
            steps_besd[0].inputs,
            [
                Path(f"{expected_prefix_1}.esi"),
                Path(f"{expected_prefix_1}.epi"),
                Path(f"{expected_prefix_1}.besd"),
                paths.build_manifest_path("OGS-00001", root="/temporary/scratch/root"),
            ],
        )
        self.assertEqual(steps_besd[1].argv[2], str(expected_store_p_1))

    def test_ragged_besd_specific_arguments(self) -> None:
        """OGS-00001 (BESD) build step receives correct positionals, --analyses, and 4 explicit inputs."""
        steps = plan(self.bundle_00001)
        build_step = steps[0]
        record_check()
        self.assertEqual(build_step.argv[0], "opengwasdb")
        self.assertEqual(build_step.argv[1], "build-ragged-besd")
        self.assertEqual(build_step.argv[2], "/data/opengwasdb/raw/eqtlgen/pilot-10")
        self.assertEqual(build_step.argv[3], "/data/opengwasdb/stores-0.4.0/OGS-00001/store.opengwasdb")
        self.assertIn("--store-id", build_step.argv)
        idx_store = build_step.argv.index("--store-id")
        self.assertEqual(build_step.argv[idx_store + 1], "OGS-00001")
        self.assertIn("--release-id", build_step.argv)
        idx_rel = build_step.argv.index("--release-id")
        self.assertEqual(build_step.argv[idx_rel + 1], "OGS-00001")
        self.assertIn("--analyses", build_step.argv)
        idx_ana = build_step.argv.index("--analyses")
        self.assertEqual(
            build_step.argv[idx_ana + 1],
            str(paths.build_manifest_path("OGS-00001")),
        )
        self.assertIn("--source-build", build_step.argv)
        idx_sb = build_step.argv.index("--source-build")
        self.assertEqual(build_step.argv[idx_sb + 1], "hg19")
        self.assertIn("--tissue", build_step.argv)
        idx_tis = build_step.argv.index("--tissue")
        self.assertEqual(build_step.argv[idx_tis + 1], "whole_blood")

        # Explicit sibling inputs + the derived build manifest
        expected_inputs = [
            Path("/data/opengwasdb/raw/eqtlgen/pilot-10.esi"),
            Path("/data/opengwasdb/raw/eqtlgen/pilot-10.epi"),
            Path("/data/opengwasdb/raw/eqtlgen/pilot-10.besd"),
            paths.build_manifest_path("OGS-00001"),
        ]
        self.assertEqual(build_step.inputs, expected_inputs)

    def test_ragged_besd_source_build_tied_to_provenance(self) -> None:
        """--source-build hg19 is independently asserted against real source provenance."""
        # 1. Authoritative metadata in release.yaml source_snapshot records hg19
        source_snapshot = self.bundle_00001.release.get("source_snapshot")
        self.assertIsInstance(source_snapshot, dict)
        record_check()
        self.assertEqual(source_snapshot.get("source_genome_build"), "hg19")

        # 2. Planned --source-build option matches this provenance exactly
        steps = plan(self.bundle_00001)
        build_step = steps[0]
        self.assertIn("--source-build", build_step.argv)
        idx_sb = build_step.argv.index("--source-build")
        planned_source_build = build_step.argv[idx_sb + 1]
        record_check()
        self.assertEqual(planned_source_build, source_snapshot.get("source_genome_build"))

        # 3. BESD positional prefix is the bundle-recorded source snapshot path
        self.assertEqual(build_step.argv[2], source_snapshot.get("besd_prefix"))
        self.assertEqual(build_step.argv[2], "/data/opengwasdb/raw/eqtlgen/pilot-10")
        self.assertNotIn("eqtlgen-cis-pilot/releases", build_step.argv[2])
        self.assertIn(Path("/data/opengwasdb/raw/eqtlgen/pilot-10.epi"), build_step.inputs)
        record_check()

    def test_ragged_ssf_vs_besd_seam_separation(self) -> None:
        """Regressions separating SSF and BESD ragged observed-only planning semantics."""
        steps_besd = plan(self.bundle_00001)
        steps_ssf = plan(self.bundle_00006)

        # 1. Step counts: Ragged's documented Store envelope excludes
        # overview.html, while SSF still has its separate top-hits step.
        record_check()
        self.assertEqual(
            [s.name for s in steps_besd], ["build", "validate", *COMPLETION_STEPS_00001]
        )
        self.assertEqual([s.name for s in steps_ssf], ["build", "top-hits", "clump", "validate"])

        # 2. Build positional arguments: BESD takes prefix and output; SSF takes manifest, source_dir, and output
        build_besd = steps_besd[0]
        build_ssf = steps_ssf[0]
        record_check()
        self.assertEqual(build_besd.argv[1], "build-ragged-besd")
        self.assertEqual(build_besd.argv[2], "/data/opengwasdb/raw/eqtlgen/pilot-10")
        self.assertEqual(build_besd.argv[3], "/data/opengwasdb/stores-0.4.0/OGS-00001/store.opengwasdb")

        self.assertEqual(build_ssf.argv[1], "build-ragged-ssf")
        self.assertEqual(build_ssf.argv[2], str(paths.build_manifest_path("OGS-00006")))
        self.assertEqual(build_ssf.argv[3], "/data/opengwasdb/stores-0.4.0/OGS-00006/source")
        self.assertEqual(build_ssf.argv[4], "/data/opengwasdb/stores-0.4.0/OGS-00006/store.opengwasdb")

        # 3. BESD passes --analyses option for analytical metadata overlay; SSF takes manifest as positional 1
        self.assertIn("--analyses", build_besd.argv)
        self.assertNotIn("--analyses", build_ssf.argv)

        # 4. Inputs: BESD enumerates sibling files + manifest; SSF has manifest
        record_check()
        self.assertEqual(
            build_besd.inputs,
            [
                Path("/data/opengwasdb/raw/eqtlgen/pilot-10.esi"),
                Path("/data/opengwasdb/raw/eqtlgen/pilot-10.epi"),
                Path("/data/opengwasdb/raw/eqtlgen/pilot-10.besd"),
                paths.build_manifest_path("OGS-00001"),
            ],
        )
        # SSF has the manifest, and the recorded regions it records in the
        # Store (#459); a BESD bundle records none.
        self.assertEqual(
            build_ssf.inputs,
            [
                paths.build_manifest_path("OGS-00006"),
                paths.regions_table_path("OGS-00006"),
            ],
        )

    def test_a_build_that_takes_no_regions_is_refused_a_bundle_that_carries_them(self) -> None:
        """A carried table the command cannot take is refused, not silently dropped (#459).

        `build-ragged-besd` takes a BESD prefix, not `--regions`, so a bundle
        that records regions and asks for it would build a Store with none --
        the failure `_column_map_arguments` refuses for a carried Column Map.
        """
        recorded = Path("stores/OGS-00001/sidecars/sparse_regions.tsv")
        carrying = replace(self.bundle_00001, sparse_regions_path=recorded)
        with self.assertRaises(ValueError) as ctx:
            plan(carrying)
        record_check()
        message = str(ctx.exception)
        self.assertIn("OGS-00001", message)
        self.assertIn("build-ragged-besd", message)
        self.assertIn("regions", message)
        # The same bundle without a table plans exactly as its golden does.
        assert_steps_match_golden(self, plan(self.bundle_00001), self.golden_path_00001)

    def test_ragged_build_subdispatch_table(self) -> None:
        """Both ragged observed-only build subcommands are configured with distinct argv shapes."""
        record_check()
        self.assertIn("build-ragged-ssf", COMMANDS)
        self.assertEqual(COMMANDS["build-ragged-ssf"].phase, "build")
        self.assertIn("build-ragged-besd", COMMANDS)
        self.assertEqual(COMMANDS["build-ragged-besd"].phase, "build")
        self.assertNotEqual(
            COMMANDS["build-ragged-ssf"].positionals,
            COMMANDS["build-ragged-besd"].positionals,
        )

        # Calling with unconfigured ragged build command raises NotImplementedError
        unsupported_ragged_bundle = Bundle(
            store_id="OGS-00001",
            root=Path("stores/OGS-00001"),
            release=self.bundle_00001.release,
            build={
                "store_id": "OGS-00001",
                "layout": "ragged",
                "completion_state": "observed_only",
                "build": {"command": "build-ragged-unknown"},
                "post": {},
            },
            analyses_path=self.bundle_00001.analyses_path,
        )
        with self.assertRaises(NotImplementedError) as ctx:
            plan(unsupported_ragged_bundle)
        record_check()
        self.assertIn("Unsupported ragged build command 'build-ragged-unknown'", str(ctx.exception))

    def test_ragged_besd_requires_recorded_source_snapshot(self) -> None:
        """BESD planning reads source_snapshot.besd_prefix and errors clearly when absent."""
        release_base = {
            "store_id": "OGS-00097",
            "label": "synthetic-besd",
            "association_coverage": "cis",
            "family": "custom-besd-family",
            "status": "accepted",
        }
        build_base = {
            "store_id": "OGS-00097",
            "layout": "ragged",
            "completion_state": "observed_only",
            "build": {"command": "build-ragged-besd"},
            "post": {"top_hits": False, "rho": False, "overview": False, "validate": True},
        }

        no_snapshot = Bundle(
            store_id="OGS-00097",
            root=Path("stores/OGS-00097"),
            release=release_base,
            build=build_base,
            analyses_path=Path("stores/OGS-00097/analyses.tsv"),
        )
        with self.assertRaises(ValueError) as ctx:
            plan(no_snapshot)
        record_check()
        self.assertIn("source_snapshot", str(ctx.exception))
        self.assertIn("besd_prefix", str(ctx.exception))

        for bad_prefix in (None, "", "   ", 42):
            bad_snapshot = Bundle(
                store_id="OGS-00097",
                root=Path("stores/OGS-00097"),
                release={**release_base, "source_snapshot": {"besd_prefix": bad_prefix}},
                build=build_base,
                analyses_path=Path("stores/OGS-00097/analyses.tsv"),
            )
            with self.assertRaises(ValueError) as ctx:
                plan(bad_snapshot)
            record_check()
            self.assertIn("source_snapshot.besd_prefix", str(ctx.exception))

    def test_ragged_options_passthrough(self) -> None:
        """build.options flags pass through generically without interpretation."""
        synthetic_bundle = Bundle(
            store_id="OGS-00096",
            root=Path("stores/OGS-00096"),
            release={
                "store_id": "OGS-00096",
                "family": "custom-ragged-family",
                "association_coverage": "cis",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00096",
                "layout": "ragged",
                "completion_state": "observed_only",
                "build": {
                    "command": "build-ragged-ssf",
                    "options": {
                        "allow-unverified-eaf": True,
                        "eaf-reference-ancestry": "EUR",
                    },
                },
                "post": {"top_hits": True, "rho": False, "overview": False, "validate": True},
            },
            analyses_path=Path("stores/OGS-00096/analyses.tsv"),
        )
        steps = plan(synthetic_bundle)
        build_step = steps[0]
        record_check()
        # `build-ragged-ssf` no longer takes `--stored-effect-scale` (opengwasdb ADR 0084 / #347
        # final fix): each manifest row declares its own scale, so a plan never passes one.
        self.assertNotIn("--stored-effect-scale", build_step.argv)
        for registered in ("OGS-00006", "OGS-00007", "OGS-00024", "OGS-00025", "OGS-00026"):
            self.assertNotIn("--stored-effect-scale", plan(load(registered))[0].argv, registered)

        self.assertIn("--allow-unverified-eaf", build_step.argv)
        self.assertIn("--eaf-reference-ancestry", build_step.argv)
        idx_anc = build_step.argv.index("--eaf-reference-ancestry")
        self.assertEqual(build_step.argv[idx_anc + 1], "EUR")

        validate_step_argv_against_cli(self, build_step)

    def test_a_lifting_ragged_ssf_recipe_plans_an_argv_the_pinned_cli_reads(self) -> None:
        """A GRCh37 Ragged SSF recipe names its chain in `build.options`, rendered like any option (opengwasdb#386).

        From opengwasdb v0.6.0 `build-ragged-ssf` lifts a manifest row that
        declares GRCh37, given `--chain-file`, and fails a lift that loses more
        than `--liftover-failure-threshold` of its sites. Both are recipe
        options: `plan()` composes neither and interprets neither (ADR 0023), so
        a recipe states them and the pinned CLI must read what `plan()` renders.
        No committed Ragged SSF bundle has a GRCh37 row.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            # The CLI checks the chain exists when it parses the argv.
            chain = Path(tmp) / "hg19ToHg38.over.chain.gz"
            chain.write_bytes(b"")
            lifting = Bundle(
                store_id="OGS-00095",
                root=Path("stores/OGS-00095"),
                release={"store_id": "OGS-00095", "association_coverage": "signals_only", "status": "accepted"},
                build={
                    "store_id": "OGS-00095",
                    "layout": "ragged",
                    "completion_state": "observed_only",
                    "build": {
                        "command": "build-ragged-ssf",
                        "options": {"chain-file": str(chain), "liftover-failure-threshold": 0.02},
                    },
                    "post": {"top_hits": False, "rho": False, "overview": False, "validate": True},
                },
                analyses_path=Path("stores/OGS-00095/analyses.tsv"),
            )
            build_step = plan(lifting)[0]
            argv = build_step.argv
            self.assertEqual(argv[1], "build-ragged-ssf")
            self.assertEqual(argv[argv.index("--chain-file") + 1], str(chain))
            self.assertEqual(argv[argv.index("--liftover-failure-threshold") + 1], "0.02")
            record_check()

            command = typer.main.get_command(opengwasdb_cli.app).commands["build-ragged-ssf"]
            try:
                params = command.make_context("build-ragged-ssf", list(argv[2:])).params
            except Exception as exc:  # noqa: BLE001 -- the parser's own refusal is the finding
                self.fail(f"the pinned build-ragged-ssf does not read {argv}: {exc}")
            self.assertEqual(Path(params["chain_file"]), chain)
            self.assertEqual(params["liftover_failure_threshold"], 0.02)
            record_check()

    def test_a_recipe_may_not_set_the_declared_coverage(self) -> None:
        """`--association-coverage` is the release's declaration, never a Build Recipe option (#341).

        The declaration is in `release.yaml` (ADR 0040), so a recipe that also
        rendered the flag would either duplicate it (the CLI takes the last) or
        contradict the release. ADR 0004 makes the recipe the wrong home for it
        besides: changing it would make a new Store Release.
        """
        for options in (
            {"association-coverage": "cis"},
            {"--association-coverage": "cis"},
            # The `=value` spelling renders as one token, and click takes the
            # last value an option is given, so a recipe could otherwise
            # override the declaration with a flag `plan()` never sees as one.
            {"association-coverage=cis": True},
            {"--association-coverage=cis": True},
            {"association-coverage": "cis", "association-coverage=signals_only": True},
        ):
            with self.subTest(options=options):
                with self.assertRaisesRegex(ValueError, "association-coverage"):
                    plan(self._declared_coverage_bundle(options))
                record_check()

    def test_an_eq_spelling_would_reach_the_builder_last(self) -> None:
        """Why the refusal has to recognise `--flag=value`: the pinned CLI takes the last one (#341).

        `render_options` renders `{key: value}` verbatim (ADR 0023), so a
        recipe's `association-coverage=cis` becomes the single token
        `--association-coverage=cis`. Parsing that after the declared pair with
        the CLI's own parser yields `cis`, which is the override the refusal
        above exists to stop.
        """
        rendered = render_options({"association-coverage=cis": True})
        record_check()
        self.assertEqual(rendered, ["--association-coverage=cis"])
        declared = ["--association-coverage", "signals_only"]

        import typer
        from opengwasdb.cli.main import app

        build = typer.main.get_command(app).commands["build-ragged-ssf"]
        parser = build.make_parser(build.context_class(build))
        parsed, _, _ = parser.parse_args(
            args=[
                "manifest.tsv", "filtered", "store",
                "--store-id", "OGS-00098", "--release-id", "OGS-00098",
                *declared, *rendered,
            ]
        )
        record_check()
        self.assertEqual(parsed["association_coverage"], "cis")

    def _declared_coverage_bundle(self, options: dict) -> Bundle:
        """A Ragged fixture bundle declaring `signals_only`, with `options` in its recipe."""
        return Bundle(
            store_id="OGS-00098",
            root=Path("stores/OGS-00098"),
            release={
                "store_id": "OGS-00098",
                "label": "declared-coverage",
                "association_coverage": "signals_only",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00098",
                "layout": "ragged",
                "completion_state": "observed_only",
                "build": {"command": "build-ragged-ssf", "options": options},
                "post": {"top_hits": False, "rho": False, "overview": False, "validate": True},
            },
            analyses_path=Path("stores/OGS-00098/analyses.tsv"),
        )

    def test_every_ragged_build_carries_its_declared_coverage(self) -> None:
        """Both Ragged builders take the release's own value; no other layout names the flag."""
        for bundle_obj, expected in (
            (self.bundle_00001, "cis"),
            (self.bundle_00006, "signals_only"),
            (self.bundle_00007, "cis_and_signals"),
        ):
            steps = plan(bundle_obj)
            argv = steps[0].argv
            record_check()
            self.assertIn("--association-coverage", argv)
            self.assertEqual(argv[argv.index("--association-coverage") + 1], expected)
            record_check()
            # Composed from the bundle, so the release cannot disagree with itself.
            self.assertEqual(bundle_obj.association_coverage, expected)
        for store_id in ("OGS-00003", "OGS-00004", "OGS-00005"):
            steps = plan(load(store_id))
            record_check()
            self.assertNotIn("--association-coverage", steps[0].argv, store_id)

    def test_ragged_pure_function_no_io_and_tripwires(self) -> None:
        """plan() on ragged performs no file or network I/O; tripwires guard calls."""

        def forbidden_io(*args, **kwargs):
            raise AssertionError(f"Forbidden I/O called with args={args}, kwargs={kwargs}")

        with mock.patch("builtins.open", side_effect=forbidden_io):
            with mock.patch.object(Path, "open", side_effect=forbidden_io):
                with mock.patch.object(Path, "exists", side_effect=forbidden_io):
                    with mock.patch.object(Path, "is_file", side_effect=forbidden_io):
                        with mock.patch.object(Path, "is_dir", side_effect=forbidden_io):
                            with mock.patch.object(Path, "stat", side_effect=forbidden_io):
                                with mock.patch("os.path.exists", side_effect=forbidden_io):
                                    with mock.patch("os.stat", side_effect=forbidden_io):
                                        steps1_a = plan(self.bundle_00001)
                                        steps1_b = plan(self.bundle_00001)
                                        steps6_a = plan(self.bundle_00006)
                                        steps6_b = plan(self.bundle_00006)
                                        steps7_a = plan(self.bundle_00007)
                                        steps7_b = plan(self.bundle_00007)
                                        record_check()
                                        self.assertEqual(steps1_a, steps1_b)
                                        record_check()
                                        self.assertEqual(steps6_a, steps6_b)
                                        record_check()
                                        self.assertEqual(steps7_a, steps7_b)


class TestPlanReferenceCompleted(unittest.TestCase):
    """Test suite for plan() focusing on Reference-Completed layouts (OGS-00002 and synthetic dense/hybrid)."""

    def setUp(self) -> None:
        self.bundle_00002 = load("OGS-00002")
        self.golden_path_00002 = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00002.json"

    def test_ogs_00002_golden_steps(self) -> None:
        """OGS-00002 (Reference-Completed Ragged) produces exact golden Steps matching OGS-00002.json."""
        actual_steps = plan(self.bundle_00002)
        assert_steps_match_golden(self, actual_steps, self.golden_path_00002)

    def test_ogs_00002_argv_validation_against_real_cli(self) -> None:
        """Every argv produced for OGS-00002 parses against the real pinned opengwasdb CLI."""
        steps = plan(self.bundle_00002)
        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_a_two_id_ragged_child_with_recorded_regions_is_given_none(self) -> None:
        """A completion takes no `--regions`, even where its own bundle records a table (#459).

        The table is the build's input: `build-ragged-ssf` writes it into the
        Store as `regions.tsv`, and completion reads it from there
        (opengwas/opengwasdb#430). A two-id child plans no build, so its
        completion is given no flag and reads the parent's recorded regions.
        """
        recorded = Path("stores/OGS-00088/sidecars/sparse_regions.tsv")
        child = Bundle(
            store_id="OGS-00088",
            root=Path("stores/OGS-00088"),
            release={"store_id": "OGS-00088", "derived_from": "OGS-00077", "status": "accepted"},
            build={
                "store_id": "OGS-00088",
                "layout": "ragged",
                "completion_state": "reference_completed",
                "complete": {
                    "command": "complete-ragged",
                    "options": {"ld-panel": "/data/test/panel", "ancestry": "EUR"},
                },
                "post": {"top_hits": False, "rho": False, "overview": False, "validate": True},
            },
            analyses_path=Path("stores/OGS-00088/analyses.tsv"),
            sparse_regions_path=recorded,
        )
        steps = plan(child, artifact_root="/custom/artifact/root")
        record_check()
        # It reads the parent's `regions.tsv`, so a carried table is not refused:
        # a plan with no build step is outside the flag altogether.
        self.assertIs(child.sparse_regions_path, recorded)
        self.assertNotIn("build", [step.name for step in steps])
        for step in steps:
            self.assertNotIn("--regions", step.argv, step.name)
            self.assertNotIn(
                paths.regions_table_path("OGS-00088", root="/custom/artifact/root"),
                step.inputs,
                step.name,
            )

    def test_parent_store_path_derived_solely_from_derived_from(self) -> None:
        """Parent store path is derived purely from release.yaml derived_from and artifact root."""
        synthetic_bundle = Bundle(
            store_id="OGS-00088",
            root=Path("stores/OGS-00088"),
            release={
                "store_id": "OGS-00088",
                "family": "custom-family",
                "derived_from": "OGS-00077",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00088",
                "layout": "ragged",
                "completion_state": "reference_completed",
                "complete": {
                    "command": "complete-ragged",
                    "options": {
                        "ld-panel": "/data/test/panel",
                        "ancestry": "EUR",
                    },
                },
                "post": {"top_hits": False, "rho": False, "overview": False, "validate": True},
            },
            analyses_path=Path("stores/OGS-00088/analyses.tsv"),
        )
        steps = plan(synthetic_bundle, artifact_root="/custom/artifact/root")
        complete_step = steps[0]
        record_check()
        self.assertEqual(complete_step.name, "complete")
        self.assertEqual(complete_step.argv[0], "opengwasdb")
        self.assertEqual(complete_step.argv[1], "complete-ragged")
        # Positional 1 is parent store path
        self.assertEqual(complete_step.argv[2], "/custom/artifact/root/OGS-00077/store.opengwasdb")
        # Positional 2 is child store path
        self.assertEqual(complete_step.argv[3], "/custom/artifact/root/OGS-00088/store.opengwasdb")
        # Flags
        self.assertIn("--release-id", complete_step.argv)
        idx_rel = complete_step.argv.index("--release-id")
        self.assertEqual(complete_step.argv[idx_rel + 1], "OGS-00088")
        # Inputs & outputs
        self.assertEqual(complete_step.inputs, [Path("/custom/artifact/root/OGS-00077/store.opengwasdb")])
        self.assertEqual(complete_step.outputs, [Path("/custom/artifact/root/OGS-00088/store.opengwasdb")])

    def test_missing_derived_from_rejected(self) -> None:
        """A Ragged reference-completed bundle without derived_from or a build block is refused at planning."""
        for missing_val in (None, ""):
            bundle_no_parent = Bundle(
                store_id="OGS-00088",
                root=Path("stores/OGS-00088"),
                release={
                    "store_id": "OGS-00088",
                    "family": "custom-family",
                    "derived_from": missing_val,
                    "status": "accepted",
                },
                build={
                    "store_id": "OGS-00088",
                    "layout": "ragged",
                    "completion_state": "reference_completed",
                    "complete": {"command": "complete-ragged"},
                    "post": {},
                },
                analyses_path=Path("stores/OGS-00088/analyses.tsv"),
            )
            # Without a parent it is a single-id release, which completes its
            # own Store, so it must build that Store first (ADR 0037).
            with self.assertRaises(ValueError) as ctx:
                plan(bundle_no_parent)
            record_check()
            self.assertIn("must declare a 'build' block", str(ctx.exception))
            self.assertIn("ADR 0037", str(ctx.exception))

    def test_malformed_derived_from_rejected(self) -> None:
        """Reference-completed bundle with malformed derived_from raises ValueError."""
        bundle_bad_parent = Bundle(
            store_id="OGS-00088",
            root=Path("stores/OGS-00088"),
            release={
                "store_id": "OGS-00088",
                "family": "custom-family",
                "derived_from": "bad_parent_id",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00088",
                "layout": "ragged",
                "completion_state": "reference_completed",
                "complete": {"command": "complete-ragged"},
                "post": {},
            },
            analyses_path=Path("stores/OGS-00088/analyses.tsv"),
        )
        with self.assertRaises(ValueError) as ctx:
            plan(bundle_bad_parent)
        record_check()
        self.assertIn("Invalid store_id format", str(ctx.exception))

    def test_complete_dense_planning_and_cli_validation(self) -> None:
        """Dense reference completion plans complete-dense step, optional rho, and parses against real CLI."""
        synthetic_bundle = Bundle(
            store_id="OGS-00030",
            root=Path("stores/OGS-00030"),
            release={
                "store_id": "OGS-00030",
                "family": "finngen-r13",
                "derived_from": "OGS-00003",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00030",
                "layout": "dense",
                "completion_state": "reference_completed",
                "complete": {
                    "command": "complete-dense",
                    "options": {
                        "ld-panel": "/data/opengwasdb/reference/hgdp1kgp-hg38/panel",
                        "ancestry": "EUR",
                        "min-cor": 0.8,
                        "thresh": 0.95,
                        "n-workers": 16,
                    },
                },
                "post": {"top_hits": False, "rho": True, "overview": True, "validate": True},
            },
            analyses_path=Path("stores/OGS-00030/analyses.tsv"),
        )
        steps = plan(synthetic_bundle)
        record_check()
        self.assertEqual([s.name for s in steps], ["complete", "rho", "overview", "validate"])

        complete_step = steps[0]
        self.assertEqual(
            complete_step.argv,
            [
                "opengwasdb",
                "complete-dense",
                "/data/opengwasdb/stores-0.4.0/OGS-00003/store.opengwasdb",
                "/data/opengwasdb/stores-0.4.0/OGS-00030/store.opengwasdb",
                "--release-id",
                "OGS-00030",
                "--ld-panel",
                "/data/opengwasdb/reference/hgdp1kgp-hg38/panel",
                "--ancestry",
                "EUR",
                "--min-cor",
                "0.8",
                "--thresh",
                "0.95",
                "--n-workers",
                "16",
            ],
        )
        self.assertEqual(
            complete_step.inputs, [Path("/data/opengwasdb/stores-0.4.0/OGS-00003/store.opengwasdb")]
        )
        self.assertEqual(
            complete_step.outputs, [Path("/data/opengwasdb/stores-0.4.0/OGS-00030/store.opengwasdb")]
        )

        # Validate every planned step argv against real CLI
        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_complete_hybrid_planning_and_cli_validation(self) -> None:
        """Hybrid reference completion plans complete-hybrid step and parses against real CLI."""
        synthetic_bundle = Bundle(
            store_id="OGS-00040",
            root=Path("stores/OGS-00040"),
            release={
                "store_id": "OGS-00040",
                "family": "gwas-catalog-eur-hybrid",
                "derived_from": "OGS-00004",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00040",
                "layout": "hybrid",
                "completion_state": "reference_completed",
                "complete": {
                    "command": "complete-hybrid",
                    "options": {
                        "ld-panel": "/data/opengwasdb/reference/hgdp1kgp-hg38/panel",
                        "ancestry": "EUR",
                        "min-cor": 0.7,
                        "thresh": 0.9,
                        "n-workers": 8,
                    },
                },
                "post": {"top_hits": False, "rho": False, "overview": True, "validate": True},
            },
            analyses_path=Path("stores/OGS-00040/analyses.tsv"),
        )
        steps = plan(synthetic_bundle)
        record_check()
        self.assertEqual([s.name for s in steps], ["complete", "overview", "validate"])

        complete_step = steps[0]
        self.assertEqual(
            complete_step.argv,
            [
                "opengwasdb",
                "complete-hybrid",
                "/data/opengwasdb/stores-0.4.0/OGS-00004/store.opengwasdb",
                "/data/opengwasdb/stores-0.4.0/OGS-00040/store.opengwasdb",
                "--release-id",
                "OGS-00040",
                "--ld-panel",
                "/data/opengwasdb/reference/hgdp1kgp-hg38/panel",
                "--ancestry",
                "EUR",
                "--min-cor",
                "0.7",
                "--thresh",
                "0.9",
                "--n-workers",
                "8",
            ],
        )
        # The LD panel `--ld-panel` names is a material input, as for a Store completing its own (#627).
        self.assertEqual(
            complete_step.inputs,
            [
                Path("/data/opengwasdb/stores-0.4.0/OGS-00004/store.opengwasdb"),
                Path("/data/opengwasdb/reference/hgdp1kgp-hg38/panel"),
            ],
        )
        self.assertEqual(
            complete_step.outputs, [Path("/data/opengwasdb/stores-0.4.0/OGS-00040/store.opengwasdb")]
        )

        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_complete_ragged_planning_and_cli_validation(self) -> None:
        """Ragged reference completion plans complete-ragged step and parses against real CLI."""
        synthetic_bundle = Bundle(
            store_id="OGS-00050",
            root=Path("stores/OGS-00050"),
            release={
                "store_id": "OGS-00050",
                "family": "custom-ragged",
                "derived_from": "OGS-00006",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00050",
                "layout": "ragged",
                "completion_state": "reference_completed",
                "complete": {
                    "command": "complete-ragged",
                    "options": {
                        "ld-panel": "/data/opengwasdb/reference/hgdp1kgp-hg38/panel",
                        "ancestry": "AFR",
                        "cis-window-bp": 500000,
                        "min-cor": 0.75,
                    },
                },
                "post": {"top_hits": False, "rho": False, "overview": False, "validate": True},
            },
            analyses_path=Path("stores/OGS-00050/analyses.tsv"),
        )
        steps = plan(synthetic_bundle)
        record_check()
        self.assertEqual([s.name for s in steps], ["complete", "validate"])

        complete_step = steps[0]
        self.assertEqual(
            complete_step.argv,
            [
                "opengwasdb",
                "complete-ragged",
                "/data/opengwasdb/stores-0.4.0/OGS-00006/store.opengwasdb",
                "/data/opengwasdb/stores-0.4.0/OGS-00050/store.opengwasdb",
                "--release-id",
                "OGS-00050",
                "--ld-panel",
                "/data/opengwasdb/reference/hgdp1kgp-hg38/panel",
                "--ancestry",
                "AFR",
                "--cis-window-bp",
                "500000",
                "--min-cor",
                "0.75",
            ],
        )
        self.assertEqual(
            complete_step.inputs, [Path("/data/opengwasdb/stores-0.4.0/OGS-00006/store.opengwasdb")]
        )
        self.assertEqual(
            complete_step.outputs, [Path("/data/opengwasdb/stores-0.4.0/OGS-00050/store.opengwasdb")]
        )

        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_complete_ragged_overview_rejected(self) -> None:
        """Ragged completion cannot add overview.html to its closed Store envelope."""
        invalid = Bundle(
            store_id=self.bundle_00002.store_id,
            root=self.bundle_00002.root,
            release=self.bundle_00002.release,
            build={
                **self.bundle_00002.build,
                "post": {
                    **(self.bundle_00002.build.get("post") or {}),
                    "overview": True,
                },
            },
            analyses_path=self.bundle_00002.analyses_path,
        )
        with self.assertRaises(ValueError) as ctx:
            plan(invalid)
        record_check()
        self.assertIn(
            "overview post-processing is not supported for ragged-completed layout",
            str(ctx.exception),
        )

    def test_reference_completed_top_hits_rejected(self) -> None:
        """Configuring top_hits: true on any reference-completed layout raises ValueError (built inline)."""
        configs = [
            ("dense", "complete-dense", "dense-completed"),
            ("hybrid", "complete-hybrid", "hybrid-completed"),
            ("ragged", "complete-ragged", "ragged-completed"),
        ]
        for layout, cmd, expected_layout_name in configs:
            bundle_invalid_top_hits = Bundle(
                store_id="OGS-00060",
                root=Path("stores/OGS-00060"),
                release={
                    "store_id": "OGS-00060",
                    "family": "test-family",
                    "derived_from": "OGS-00001",
                    "status": "accepted",
                },
                build={
                    "store_id": "OGS-00060",
                    "layout": layout,
                    "completion_state": "reference_completed",
                    # `complete-hybrid` is planned only with the LD panel it reads (#627).
                    "complete": {"command": cmd, "options": {"ld-panel": "/data/ld"} if layout == "hybrid" else {}},
                    "post": {
                        "top_hits": True,
                        "rho": False,
                        "overview": True,
                        "validate": True,
                    },
                },
                analyses_path=Path("stores/OGS-00060/analyses.tsv"),
            )
            with self.assertRaises(ValueError) as ctx:
                plan(bundle_invalid_top_hits)
            record_check()
            self.assertIn(
                f"top_hits post-processing is not supported or built inline for {expected_layout_name} layout",
                str(ctx.exception),
            )

    def test_hybrid_completed_rho_planned(self) -> None:
        """rho: true on a Hybrid completion plans build-dense-rho on the completed Store (#529)."""
        bundle_rho = Bundle(
            store_id="OGS-00060",
            root=Path("stores/OGS-00060"),
            release={"store_id": "OGS-00060", "family": "test-family", "derived_from": "OGS-00001", "status": "accepted"},
            build={
                "store_id": "OGS-00060",
                "layout": "hybrid",
                "completion_state": "reference_completed",
                "complete": {"command": "complete-hybrid", "options": {"ld-panel": "/data/ld"}},
                "post": {"top_hits": False, "rho": True, "overview": False, "validate": True},
            },
            analyses_path=Path("stores/OGS-00060/analyses.tsv"),
        )
        steps = plan(bundle_rho)
        record_check()
        rho = [s for s in steps if s.name == "rho"]
        self.assertEqual(len(rho), 1)
        self.assertEqual(rho[0].argv[:2], ["opengwasdb", "build-dense-rho"])

    def test_reference_completed_rho_ragged_only_refused(self) -> None:
        """rho: true is rejected on ragged-completed, but allowed on dense- and hybrid-completed."""
        for layout, cmd, expected_layout_name in [
            ("ragged", "complete-ragged", "ragged-completed"),
        ]:
            bundle_invalid_rho = Bundle(
                store_id="OGS-00060",
                root=Path("stores/OGS-00060"),
                release={
                    "store_id": "OGS-00060",
                    "family": "test-family",
                    "derived_from": "OGS-00001",
                    "status": "accepted",
                },
                build={
                    "store_id": "OGS-00060",
                    "layout": layout,
                    "completion_state": "reference_completed",
                    "complete": {"command": cmd, "options": {}},
                    "post": {
                        "top_hits": False,
                        "rho": True,
                        "overview": True,
                        "validate": True,
                    },
                },
                analyses_path=Path("stores/OGS-00060/analyses.tsv"),
            )
            with self.assertRaises(ValueError) as ctx:
                plan(bundle_invalid_rho)
            record_check()
            self.assertIn(
                f"rho post-processing is valid only for dense and hybrid layouts, not the ragged layout ('{expected_layout_name}')",
                str(ctx.exception),
            )

    def test_reference_completed_post_flags_selective_toggle(self) -> None:
        """Individual post flags toggle corresponding steps on reference-completed releases."""
        bundle_val_only = Bundle(
            store_id=self.bundle_00002.store_id,
            root=self.bundle_00002.root,
            release=self.bundle_00002.release,
            build={
                **self.bundle_00002.build,
                "post": {
                    "top_hits": False,
                    "rho": False,
                    "overview": False,
                    "validate": True,
                },
            },
            analyses_path=self.bundle_00002.analyses_path,
        )
        steps = plan(bundle_val_only)
        record_check()
        self.assertEqual([s.name for s in steps], ["complete", "validate"])

    def test_reference_completed_override_artifact_root(self) -> None:
        """Passing explicit artifact_root to plan() overrides the built-in default for completion."""
        steps = plan(self.bundle_00002, artifact_root="/temporary/scratch/root")
        expected_parent_p = Path("/temporary/scratch/root/OGS-00001/store.opengwasdb")
        expected_store_p = Path("/temporary/scratch/root/OGS-00002/store.opengwasdb")
        record_check()
        self.assertEqual(steps[0].inputs, [expected_parent_p])
        self.assertEqual(steps[0].outputs, [expected_store_p])
        self.assertEqual(steps[0].argv[2], str(expected_parent_p))
        self.assertEqual(steps[0].argv[3], str(expected_store_p))
        self.assertEqual(steps[1].argv[2], str(expected_store_p))

    def test_reference_completed_pure_function_no_io_and_tripwires(self) -> None:
        """plan() on reference-completed performs no file or network I/O; tripwires guard calls."""

        def forbidden_io(*args, **kwargs):
            raise AssertionError(f"Forbidden I/O called with args={args}, kwargs={kwargs}")

        with mock.patch("builtins.open", side_effect=forbidden_io):
            with mock.patch.object(Path, "open", side_effect=forbidden_io):
                with mock.patch.object(Path, "exists", side_effect=forbidden_io):
                    with mock.patch.object(Path, "is_file", side_effect=forbidden_io):
                        with mock.patch.object(Path, "is_dir", side_effect=forbidden_io):
                            with mock.patch.object(Path, "stat", side_effect=forbidden_io):
                                with mock.patch("os.path.exists", side_effect=forbidden_io):
                                    with mock.patch("os.stat", side_effect=forbidden_io):
                                        steps2_a = plan(self.bundle_00002)
                                        steps2_b = plan(self.bundle_00002)
                                        record_check()
                                        self.assertEqual(steps2_a, steps2_b)

    def test_unsupported_completion_command_rejected(self) -> None:
        """Unsupported completion command raises NotImplementedError."""
        for layout, state in [
            ("dense", "complete-dense-unknown"),
            ("hybrid", "complete-hybrid-unknown"),
            ("ragged", "complete-ragged-unknown"),
        ]:
            bad_bundle = Bundle(
                store_id="OGS-00060",
                root=Path("stores/OGS-00060"),
                release={
                    "store_id": "OGS-00060",
                    "family": "test-family",
                    "derived_from": "OGS-00001",
                    "status": "accepted",
                },
                build={
                    "store_id": "OGS-00060",
                    "layout": layout,
                    "completion_state": "reference_completed",
                    "complete": {"command": state},
                    "post": {},
                },
                analyses_path=Path("stores/OGS-00060/analyses.tsv"),
            )
            with self.assertRaises(NotImplementedError) as ctx:
                plan(bad_bundle)
            record_check()
            self.assertIn("Unsupported", str(ctx.exception))

    def test_plan_passes_when_host_source_paths_absent(self) -> None:
        """Regression test for CI (PR #121): all 7 bundles plan successfully when host paths are absent."""
        orig_exists = Path.exists

        def absent_host_exists(self: Path) -> bool:
            p_str = str(self)
            if p_str.startswith("/data/besd") or p_str.startswith("/data/opengwasdb"):
                return False
            return orig_exists(self)

        with mock.patch.object(Path, "exists", absent_host_exists):
            # Assert physical path is reported absent under mock
            self.assertFalse(Path("/data/besd/eqtlgen-sparse.epi").exists())
            self.assertFalse(Path("/data/opengwasdb/eqtlgen-cis-pilot/releases/pilot-10/source/pilot-10.epi").exists())

            # Verify plan() succeeds for all registered bundles without raising or requiring host existence
            for sid in EARLY_REGISTERED:
                b = load(sid)
                steps = plan(b)
                record_check()
                self.assertGreater(len(steps), 0, f"{sid} produced steps when host paths are absent")


class TestPlanSingleIdReferenceCompleted(unittest.TestCase):
    """A reference-completed release without `derived_from` plans two phases under one id (ADR 0037).

    The fixture is OGS-00003's committed recipe gaining a `complete` block,
    which is the one amendment ADR 0037 allows. Its build phase must be
    exactly what OGS-00003 plans today, because that is what lets a Store
    built before single-id completion be completed without a rebuild.
    """

    GOLDEN = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00003-single-id-completed.json"
    STORE = "/data/opengwasdb/stores-0.4.0/OGS-00003/store.opengwasdb"
    COMPLETE_BLOCK = {
        "command": "complete-dense",
        "options": {
            "ld-panel": "/data/opengwasdb/reference/ld/hgdp1kgp-hg38",
            "ancestry": "EUR",
            "n-workers": 16,
        },
    }

    def completed(self, layout: str = "dense", **build: object) -> Bundle:
        observed = load("OGS-00003")
        # The fixture plans no Rho Matrix, as the golden pins: OGS-00003 itself
        # declares `post.rho` since #514, and these tests are about completion.
        observed_post = {k: v for k, v in observed.build["post"].items() if k != "rho"}
        return Bundle(
            store_id=observed.store_id,
            root=observed.root,
            release=observed.release,
            build={
                **observed.build,
                "post": observed_post,
                "layout": layout,
                "completion_state": "reference_completed",
                "complete": self.COMPLETE_BLOCK,
                **build,
            },
            analyses_path=observed.analyses_path,
        )

    def test_both_phases_match_the_golden(self) -> None:
        """Build phase as today, then complete, the declared post steps and validate, renamed."""
        steps = plan(self.completed())
        assert_steps_match_golden(self, steps, self.GOLDEN)

        complete = next(s for s in steps if s.name == "complete")
        record_check()
        # The source is the id's own published Store and the destination its
        # Store path: the same canonical path, told apart by its argument.
        self.assertEqual(complete.argv[2:4], [self.STORE, self.STORE])
        self.assertEqual(complete.published_store_arg, 2)
        self.assertEqual(complete.inputs, [Path(self.STORE)])
        self.assertNotIn("--store-id", complete.argv)
        self.assertEqual(complete.argv[complete.argv.index("--release-id") + 1], "OGS-00003-completed")

        build_names = {s.name for s in steps if s.phase == "build"}
        completion_names = [s.name for s in steps if s.phase == "completion"]
        self.assertEqual(
            completion_names,
            [
                "complete", "completion-indexed-subset-hm3", "completion-overview", "completion-validate",
                "completion-observed-view-check",
            ],
        )
        check = steps[-1]
        # The published Store is the first argument and is left alone by staging;
        # the staged Store is the second, the same canonical path.
        self.assertEqual(check.argv[2:4], [self.STORE, self.STORE])
        self.assertEqual(check.published_store_arg, 2)
        self.assertEqual(check.argv[check.argv.index("--seed") + 1], "20261021")
        self.assertEqual(
            check.argv[check.argv.index("--output") + 1],
            "/data/opengwasdb/stores-0.4.0/OGS-00003/work/observed-view-check.json",
        )
        self.assertFalse(build_names & set(completion_names), "every record name belongs to one phase")

        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_the_build_phase_is_the_observed_only_plan(self) -> None:
        """The build phase is OGS-00003's own golden plan without its rho and subset steps (ADR 0037, #305, #606)."""
        steps = plan(self.completed())
        # The golden carries OGS-00003's rho step since #514; this fixture
        # declares none, so the comparison drops that one step.
        with open(REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00003.json", encoding="utf-8") as f:
            golden = [item for item in json.load(f) if item["name"] not in ("rho", "indexed-subset-hm3")]
        with tempfile.TemporaryDirectory() as tmp:
            filtered = Path(tmp) / "OGS-00003-without-rho.json"
            filtered.write_text(json.dumps(golden), encoding="utf-8")
            record_check()
            assert_steps_match_golden(self, [s for s in steps if s.phase == "build"], filtered)

    def test_rho_and_the_subset_are_planned_on_the_completed_store_only(self) -> None:
        """A declared Rho Matrix and HM3 subset are built once, on the completed Store (ADR 0037, #606)."""
        steps = plan(self.completed(post={"top_hits": True, "rho": True, "overview": False}))
        record_check()
        self.assertEqual(
            [s.name for s in steps],
            [
                "build", "validate",
                "complete", "completion-rho", "completion-indexed-subset-hm3", "completion-validate",
                "completion-observed-view-check",
            ],
        )
        rho = next(s for s in steps if s.name == "completion-rho")
        self.assertEqual(rho.argv, ["opengwasdb", "build-dense-rho", self.STORE])


class TestPlanSingleIdHybridReferenceCompleted(unittest.TestCase):
    """A Hybrid release without `derived_from` completes its own Store, as a Dense one does (ADR 0037, #333).

    The fixture is OGS-00011's 0.3.0 bundle, which declared the completion
    itself from #334; since #602 it is the frozen recipe (`load_030`), because
    the committed one is #566's 0.4.0 Observed-Only build. The golden was written by the planner before Hybrid was
    admitted: its observed-only plan of OGS-00011, then its own completion
    phase for the amended bundle, which carries no layout rule of its own. The
    options that phase planned stood in for OGS-00011's own (#333); #334's
    `complete` block matched them, so the golden did not change.
    """

    GOLDEN = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00011-single-id-completed.json"
    STORE = "/data/opengwasdb/stores-0.4.0/OGS-00011/store.opengwasdb"

    def observed_only(self) -> Bundle:
        """OGS-00011 as published before it declared completion: same recipe, no `complete` block."""
        amended = load_030("OGS-00011")
        build = {key: value for key, value in amended.build.items() if key != "complete"}
        build["completion_state"] = "observed_only"
        return Bundle(
            store_id=amended.store_id,
            root=amended.root,
            release=amended.release,
            build=build,
            analyses_path=amended.analyses_path,
        )

    def test_both_phases_match_the_golden(self) -> None:
        """Build phase as today, then complete-hybrid, the HM3 subset, overview, validate and the check."""
        steps = plan(load_030("OGS-00011"))
        assert_steps_match_golden(self, steps, self.GOLDEN)
        record_check()
        self.assertEqual(
            [s.name for s in steps if s.phase == "completion"],
            [
                "complete", "completion-rho", "completion-clump", "completion-indexed-subset-hm3",
                "completion-overview", "completion-validate", "completion-observed-view-check",
            ],
        )
        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_the_build_phase_is_the_observed_only_plan(self) -> None:
        """The build phase equals the planner's observed-only plan for this bundle (ADR 0037, #305).

        `observed_only()` drops the block the way the planner does, so this
        comparison alone cannot catch a planner that drifts; the golden's build
        steps are what anchor what OGS-00011 planned before #334.
        """
        steps = plan(load_030("OGS-00011"))
        record_check()
        self.assertEqual([s for s in steps if s.phase == "build"], plan(build_phase_bundle(self.observed_only())))


class TestPlanCPRAReferences(unittest.TestCase):
    ROOT = Path("/fixture/artifacts")
    STORE = ROOT / "OGS-00011" / "store.opengwasdb"
    GENOME = "/fixture/ref/grch38.byte-genome"
    DBSNP = "/fixture/ref/dbsnp"
    REFERENCES = ["--byte-genome", GENOME, "--dbsnp", DBSNP]
    LD_STORES = [
        "--ld-store", "AFR=/fixture/ld/afr",
        "--ld-store", "EUR=/fixture/ld/eur",
        "--ld-store-y", "EUR=/fixture/ld/eur-y",
        "--ld-store-mt", "AFR=/fixture/ld/afr-mt",
    ]
    LD_INPUTS = [Path("/fixture/ld") / name for name in ("afr", "eur", "eur-y", "afr-mt")]

    def bundle(self) -> Bundle:
        baseline = load("OGS-00011")
        pins = {"byte-genome": self.GENOME, "dbsnp": self.DBSNP}
        # A recipe of the fixture's own, with no `not_imputed` binding, so the bundle carries no
        # table either: the published bundle's sidecars/not_imputed.json is #618's case, not this.
        return replace(
            baseline,
            not_imputed_path=None,
            build={
                "store_id": baseline.store_id,
                "layout": "hybrid",
                "completion_state": "reference_completed",
                "build": {"command": "build-hybrid", "options": {**pins, "n-workers": 2}},
                "complete": {
                    "command": "complete-hybrid",
                    "options": {**pins, "ld-panel": "/fixture/ld/panel", "ancestry": "EUR", "n-workers": 3},
                },
                "post": {
                    "top_hits": False,
                    "overview": False,
                    "rho": False,
                    "clumps": True,
                    "validate": True,
                    "ld_stores": {"EUR": "/fixture/ld/eur", "AFR": "/fixture/ld/afr"},
                    "ld_stores_y": {"EUR": "/fixture/ld/eur-y"},
                    "ld_stores_mt": {"AFR": "/fixture/ld/afr-mt"},
                    "unassigned_ancestry": "EUR",
                },
            },
        )

    def test_same_id_hybrid_pins_both_writers_and_both_validations(self) -> None:
        steps = {step.name: step for step in plan(self.bundle(), artifact_root=self.ROOT)}
        manifest = self.STORE.parent / "work" / "analyses.tsv"
        refs = [Path(self.GENOME), Path(self.DBSNP)]
        record_check()
        self.assertEqual(steps["build"].argv, [
            "opengwasdb", "build-hybrid", str(manifest), str(self.STORE),
            "--store-id", "OGS-00011", "--release-id", "OGS-00011",
            "--admission-record", str(self.STORE.with_suffix(".opengwasdb.admission")),
            *self.REFERENCES, "--n-workers", "2",
        ])
        self.assertEqual(steps["build"].inputs, [manifest, *refs])
        record_check()
        self.assertEqual(steps["complete"].argv, [
            "opengwasdb", "complete-hybrid", str(self.STORE), str(self.STORE),
            "--release-id", "OGS-00011-completed", *self.REFERENCES,
            "--ld-panel", "/fixture/ld/panel", "--ancestry", "EUR", "--n-workers", "3",
        ])
        # The LD panel it completes from is an input, bound by content (#627).
        self.assertEqual(steps["complete"].inputs, [self.STORE, Path("/fixture/ld/panel"), *refs])
        # Clumps run once, on the completed Store; the build phase stays what the
        # Observed-Only Store was published with (ADR 0037, #606).
        record_check()
        self.assertNotIn("clump", steps)
        self.assertEqual(steps["validate"].argv, [
            "opengwasdb", "validate", str(self.STORE), "--format", "json", "--n-workers", "2", *self.REFERENCES,
        ])
        self.assertEqual(steps["validate"].inputs, [self.STORE, *refs])
        record_check()
        # Only clump takes the unassigned ancestry; validate reads it from the Clumps.
        self.assertEqual(steps["completion-clump"].argv, [
            "opengwasdb", "clump", str(self.STORE), *self.LD_STORES, "--unassigned-ancestry", "EUR",
        ])
        self.assertEqual(steps["completion-clump"].inputs, [self.STORE, *self.LD_INPUTS])
        record_check()
        self.assertEqual(steps["completion-validate"].argv, [
            "opengwasdb", "validate", str(self.STORE), "--format", "json",
            "--n-workers", "3", *self.REFERENCES, *self.LD_STORES,
        ])
        self.assertEqual(steps["completion-validate"].inputs, [self.STORE, *refs, *self.LD_INPUTS])

    def test_two_id_child_pins_completion_and_validation_without_opening_parent(self) -> None:
        baseline = self.bundle()
        child = replace(
            baseline,
            release={**baseline.release, "derived_from": "OGS-00077"},
            build={key: value for key, value in baseline.build.items() if key != "build"},
        )
        parent = self.ROOT / "OGS-00077" / "store.opengwasdb"
        refs = [Path(self.GENOME), Path(self.DBSNP)]
        with mock.patch.object(Path, "stat", side_effect=AssertionError("planning inspects a path")):
            complete, clump, validate = plan(child, artifact_root=self.ROOT)
        record_check()
        self.assertEqual(complete.name, "complete")
        self.assertEqual(complete.argv, [
            "opengwasdb", "complete-hybrid", str(parent), str(self.STORE),
            "--release-id", "OGS-00011", *self.REFERENCES,
            "--ld-panel", "/fixture/ld/panel", "--ancestry", "EUR", "--n-workers", "3",
        ])
        self.assertEqual(complete.inputs, [parent, Path("/fixture/ld/panel"), *refs])
        self.assertEqual(clump.argv, ["opengwasdb", "clump", str(self.STORE), *self.LD_STORES, "--unassigned-ancestry", "EUR"])
        self.assertEqual(validate.argv, [
            "opengwasdb", "validate", str(self.STORE), "--format", "json",
            "--n-workers", "3", *self.REFERENCES, *self.LD_STORES,
        ])
        self.assertEqual(validate.inputs, [self.STORE, *refs, *self.LD_INPUTS])

    def assert_rejected(self, bundle: Bundle, message: str) -> None:
        record_check()
        with self.assertRaises(ValueError) as problem:
            plan(bundle, artifact_root=self.ROOT)
        self.assertIn(message, str(problem.exception))
        record_check()
        self.assertTrue(any(message in error for error in check_bundle(bundle)))

    def test_same_id_completion_refuses_a_different_pin_in_either_resource(self) -> None:
        for flag in ("byte-genome", "dbsnp"):
            with self.subTest(flag=flag):
                bundle = self.bundle()
                bundle.build["complete"]["options"][flag] = "/fixture/ref/other"
                self.assert_rejected(bundle, f"complete.options must explicitly set --{flag} to the same path")

    def test_same_id_completion_does_not_fall_back_to_build_pins(self) -> None:
        bundle = self.bundle()
        del bundle.build["complete"]["options"]["byte-genome"]
        del bundle.build["complete"]["options"]["dbsnp"]
        self.assert_rejected(bundle, "complete.options must explicitly set --byte-genome to the same path")

    def test_declaring_one_pin_requires_its_companion(self) -> None:
        bundle = self.bundle()
        del bundle.build["build"]["options"]["dbsnp"]
        self.assert_rejected(bundle, "build.options must declare --dbsnp for a CPRA recipe")

    def test_two_id_child_refuses_a_missing_completion_pin(self) -> None:
        bundle = self.bundle()
        child = replace(bundle, release={**bundle.release, "derived_from": "OGS-00077"})
        del child.build["build"]
        del child.build["complete"]["options"]["dbsnp"]
        self.assert_rejected(child, "complete.options must declare --dbsnp for a CPRA recipe")

    def test_duplicate_malformed_and_inline_pin_values_are_refused(self) -> None:
        for key, value in (
            ("--dbsnp", self.DBSNP),
            ("dbsnp", ["other", self.DBSNP]),
            ("dbsnp", None),
            (f"dbsnp={self.DBSNP}", True),
        ):
            with self.subTest(key=key, value=value):
                bundle = self.bundle()
                bundle.build["build"]["options"][key] = value
                self.assert_rejected(bundle, "build.options must set --dbsnp once as a non-empty path")

    def test_each_optional_ld_mapping_requires_an_ordinary_entry_for_that_ancestry(self) -> None:
        for key in ("ld_stores_y", "ld_stores_mt"):
            with self.subTest(key=key):
                bundle = self.bundle()
                bundle.build["post"][key]["EAS"] = "/fixture/ld/eas-extra"
                self.assert_rejected(bundle, f"post.{key} requires an entry in post.ld_stores for EAS")

    def test_unassigned_ancestry_must_name_a_declared_ld_store(self) -> None:
        bundle = self.bundle()
        bundle.build["post"]["unassigned_ancestry"] = "SAS"
        self.assert_rejected(bundle, "post.unassigned_ancestry 'SAS' has no entry in post.ld_stores")

    def test_a_malformed_optional_ld_mapping_is_refused(self) -> None:
        bundle = self.bundle()
        bundle.build["post"]["ld_stores_mt"] = {"AFR": ""}
        self.assert_rejected(bundle, "post.ld_stores_mt entry 'AFR': ''")

    def test_literal_duplicate_pins_in_yaml_are_refused_during_bundle_loading(self) -> None:
        baseline = self.bundle()
        recipe = yaml.safe_dump(baseline.build, sort_keys=False)
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp)
            directory = registry / baseline.store_id
            directory.mkdir()
            (directory / "release.yaml").write_text(yaml.safe_dump(baseline.release), encoding="utf-8")
            recipe_path = directory / "build.yaml"
            for phase in ("build", "complete"):
                for flag in ("dbsnp", "byte-genome"):
                    with self.subTest(phase=phase, flag=flag):
                        before, block = recipe.split(f"\n{phase}:\n", 1)
                        marker = next(line for line in block.splitlines() if line.startswith(f"    {flag}:"))
                        block = block.replace(marker, f"{marker}\n    {flag}: /fixture/ref/other", 1)
                        recipe_path.write_text(f"{before}\n{phase}:\n{block}", encoding="utf-8")
                        loaded = load(baseline.store_id, registry_root=registry)
                        record_check()
                        self.assertTrue(
                            any(f"{phase}.options repeats CPRA pin --{flag}" in error for error in check_bundle(loaded))
                        )

            recipe_path.write_text(
                recipe.replace("    n-workers: 2", "    n-workers: 1\n    n-workers: 2", 1),
                encoding="utf-8",
            )
            loaded = load(baseline.store_id, registry_root=registry)
            record_check()
            self.assertEqual(loaded.build["build"]["options"]["n-workers"], 2)

    def test_literal_duplicate_containers_cannot_hide_cpra_pins(self) -> None:
        baseline = self.bundle()
        pinned = f"  options: {{byte-genome: {self.GENOME}, dbsnp: {self.DBSNP}}}\n"
        legacy = "  options: {n-workers: 2}\n"
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp)
            directory = registry / baseline.store_id
            directory.mkdir()
            (directory / "release.yaml").write_text(yaml.safe_dump(baseline.release), encoding="utf-8")
            recipe = directory / "build.yaml"
            for phase in ("build", "complete"):
                for first, second in ((pinned, legacy), (legacy, pinned)):
                    for key, text in (
                        (phase, f"{phase}:\n{first}{phase}:\n{second}"),
                        (f"{phase}.options", f"{phase}:\n{first}{second}"),
                    ):
                        with self.subTest(container=key, pinned_first=first == pinned):
                            recipe.write_text(text, encoding="utf-8")
                            errors = check_bundle(load(baseline.store_id, registry_root=registry))
                            record_check()
                            self.assertTrue(
                                any(f"repeats {key} with CPRA pins" in error for error in errors),
                                errors,
                            )

            recipe.write_text(
                "build:\n  options: {n-workers: 1}\n"
                f"build:\n{legacy}  options: {{n-workers: 3}}\n",
                encoding="utf-8",
            )
            loaded = load(baseline.store_id, registry_root=registry)
            record_check()
            self.assertEqual(loaded.build["build"]["options"]["n-workers"], 3)

            recipe.write_text(
                f"defaults: &defaults\n{legacy}"
                f"build:\n  <<: *defaults\n{pinned}",
                encoding="utf-8",
            )
            loaded = load(baseline.store_id, registry_root=registry)
            record_check()
            self.assertEqual(loaded.build["build"]["options"]["dbsnp"], self.DBSNP)

    def test_selected_yaml_merge_anchor_cannot_hide_repeated_cpra_containers(self) -> None:
        baseline = self.bundle()
        pinned = f"{{byte-genome: {self.GENOME}, dbsnp: {self.DBSNP}}}"
        legacy = "{n-workers: 2}"
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp)
            directory = registry / baseline.store_id
            directory.mkdir()
            (directory / "release.yaml").write_text(yaml.safe_dump(baseline.release), encoding="utf-8")
            recipe = directory / "build.yaml"
            for phase in ("build", "complete"):
                for first, second in ((pinned, legacy), (legacy, pinned)):
                    phase_entries = f"  {phase}:\n    options: {first}\n  {phase}:\n    options: {second}\n"
                    option_entries = f"  options: {first}\n  options: {second}\n"
                    for key, text in (
                        (phase, f"defaults: &defaults\n{phase_entries}<<: *defaults\n"),
                        (f"{phase}.options", f"defaults: &defaults\n{option_entries}{phase}:\n  <<: *defaults\n"),
                    ):
                        with self.subTest(container=key, pinned_first=first == pinned):
                            recipe.write_text(text, encoding="utf-8")
                            errors = check_bundle(load(baseline.store_id, registry_root=registry))
                            record_check()
                            self.assertTrue(
                                any(f"repeats {key} with CPRA pins" in error for error in errors),
                                errors,
                            )

            selected = f"preferred: &preferred\n  build:\n    options: {pinned}\n"
            shadowed = (
                f"fallback: &fallback\n  build:\n    options: {pinned}\n"
                f"  build:\n    options: {legacy}\n"
            )
            merged = f"{selected}{shadowed}<<: [*preferred, *fallback]\n"
            recipe.write_text(merged, encoding="utf-8")
            loaded = load(baseline.store_id, registry_root=registry)
            record_check()
            self.assertEqual(loaded.build["build"]["options"]["dbsnp"], self.DBSNP)

            recipe.write_text(f"{merged}build:\n  options: {legacy}\n", encoding="utf-8")
            loaded = load(baseline.store_id, registry_root=registry)
            record_check()
            self.assertEqual(loaded.build["build"]["options"], {"n-workers": 2})

    def test_ld_ancestry_must_be_representable_in_the_cli_mapping(self) -> None:
        bundle = self.bundle()
        bundle.build["post"]["ld_stores_y"] = {"EUR=other": "/fixture/ld/eur-y"}
        self.assert_rejected(bundle, "post.ld_stores_y ancestry 'EUR=other' contains '='")

    def test_cpra_validation_uses_the_ld_mappings_without_a_clump_step(self) -> None:
        bundle = self.bundle()
        bundle.build["post"]["clumps"] = False
        steps = {step.name: step for step in plan(bundle, artifact_root=self.ROOT)}
        record_check()
        self.assertNotIn("clump", steps)
        self.assertNotIn("completion-clump", steps)
        record_check()
        self.assertEqual(steps["completion-validate"].argv[-len(self.LD_STORES):], self.LD_STORES)
        self.assertEqual(steps["completion-validate"].inputs[-len(self.LD_INPUTS):], self.LD_INPUTS)
        record_check()
        self.assertNotIn("--ld-store", steps["validate"].argv)


class TestPlanPriorityCompletions(unittest.TestCase):
    """The completion, Rho and Clumps #530 amended into the priority Stores' recipes (epic #520).

    One Ragged completion (OGS-00024, sibling OGS-00013's AFR panel), one Hybrid completion
    (OGS-00032, EAS) and one Dense Store (OGS-00013) with rho and clumps. Each plans its
    completion phase as `complete`, then `completion-rho` (Dense and Hybrid only), then
    `completion-clump`, in the order #526 and #529 set; the goldens are the planner's own.

    Since #602 the committed recipes are #566's 0.4.0 Observed-Only builds, so these
    rules are held on the frozen 0.3.0 recipes (`load_030`), which #601 declares
    again, and `test_the_committed_recipes_are_observed_only_until_completion`
    holds the committed ones.
    """

    CASES = {
        "OGS-00024": ["complete", "completion-clump", "completion-validate", "completion-observed-view-check"],
        "OGS-00032": [
            "complete", "completion-rho", "completion-clump", "completion-indexed-subset-hm3",
            "completion-overview", "completion-validate", "completion-observed-view-check",
        ],
        "OGS-00013": [
            "complete", "completion-rho", "completion-clump", "completion-indexed-subset-hm3",
            "completion-overview", "completion-validate", "completion-observed-view-check",
        ],
    }

    def test_each_plan_matches_its_golden_and_orders_the_completion_phase(self) -> None:
        for store_id, completion in self.CASES.items():
            with self.subTest(store_id):
                steps = plan(load_030(store_id))
                assert_steps_match_golden(
                    self, steps, REPO_ROOT / "tests" / "plan" / "golden" / f"{store_id}-single-id-completed.json"
                )
                record_check()
                self.assertEqual([s.name for s in steps if s.phase == "completion"], completion)
                for step in steps:
                    validate_step_argv_against_cli(self, step)

    def test_the_priority_recipes_declare_their_siblings_panels(self) -> None:
        panel = "/data/opengwasdb/reference/hgdp1kgp-hg38/panel"
        expected = {"OGS-00024": ("AFR", 32), "OGS-00025": ("EAS", 32), "OGS-00026": ("SAS", 32), "OGS-00032": ("EAS", 24), "OGS-00033": ("AFR", 24)}
        for store_id, (ancestry, workers) in expected.items():
            with self.subTest(store_id):
                bundle = load_030(store_id)
                record_check()
                self.assertEqual(bundle.build["completion_state"], "reference_completed")
                self.assertEqual(
                    bundle.build["complete"]["options"], {"ld-panel": panel, "ancestry": ancestry, "n-workers": workers}
                )

    def test_the_committed_recipes_complete_on_their_ancestrys_cpra_panel(self) -> None:
        """The committed priority recipes complete on the Pan-UKB CPRA panels: the EAS and AFR Hybrids (#628; owner,
        25 Dec 2026) and the three MVP Dense Stores (#665; owner, 29 Dec 2026) at 500 components a block, and the
        three Chen Ragged Stores uncapped, since complete-ragged takes no cap (#665; owner, 30 Dec 2026)."""
        reference = "/data/opengwasdb/reference"
        expected = {
            "OGS-00013": ("AFR", f"{reference}/OGL-00013/panel", "OGL-00013", 500),
            "OGS-00014": ("AMR", f"{reference}/OGL-00015/panel", "OGL-00015", 500),
            "OGS-00015": ("EAS", f"{reference}/OGL-00014/panel", "OGL-00014", 500),
            "OGS-00024": ("AFR", f"{reference}/OGL-00013/panel", "OGL-00013", None),
            "OGS-00025": ("EAS", f"{reference}/OGL-00014/panel", "OGL-00014", None),
            "OGS-00026": ("SAS", f"{reference}/OGL-00016/panel", "OGL-00016", None),
            "OGS-00032": ("EAS", f"{reference}/OGL-00014/panel", "OGL-00014", 500),
            "OGS-00033": ("AFR", f"{reference}/OGL-00013/panel", "OGL-00013", 500),
        }
        for store_id, completion in expected.items():
            with self.subTest(store_id):
                committed = load(store_id)
                record_check()
                self.assertEqual(committed.build["completion_state"], "reference_completed")
                options = committed.build["complete"]["options"]
                self.assertEqual(
                    (options["ancestry"], options["ld-panel"], options["ld-panel-id"], options.get("max-components")), completion
                )
                # Each rebuilds a served release, so takes fresh identities (#627, #628), and one
                # rebuilt again takes the next (opengwas/opengwasdb#367).
                self.assertEqual(committed.build["release_revision"], 3 if store_id in {"OGS-00032", "OGS-00033"} else 2)
                record_check()
                self.assertEqual({s.phase for s in plan(committed)}, {"build", "completion"})

    def test_ogs_00016_stays_observed_only(self) -> None:
        """The owner ruled on 2026-11-25 that the converted META Store is completed after a rebuild from source."""
        record_check()
        self.assertEqual(load("OGS-00016").build["completion_state"], "observed_only")
        self.assertNotIn("complete", load("OGS-00016").build)


class TestPlanStage1ObservedOnly(unittest.TestCase):
    """The committed priority recipes are #566's stage-1 0.4.0 Observed-Only builds (#602).

    Each plans the build phase only: the CPRA writer with the GRCh38 Byte Genome
    and the dbSNP 157 table (opengwas/opengwasdb#546), an overview for a Dense or
    Hybrid Store, and a validate that names the same references. No completion,
    HM3 subset, Rho, Top Hits or Clumps is planned until #601.
    """

    BYTE_GENOME = "/data/opengwasdb/reference/grch38/GRCh38.primary.bytes"
    DBSNP = "/data/opengwasdb/reference/dbsnp/157/derived/cpra-rsids-v4b"

    def test_the_fixture_names_the_fifteen_priority_stores(self) -> None:
        record_check()
        self.assertEqual(
            STAGE1_PRIORITY,
            tuple(f"OGS-{n:05d}" for n in (6, 9, 11, 12, 13, 14, 15, 16, 17, 24, 25, 26, 27, 32, 33)),
        )

    def test_each_committed_recipe_pins_the_cpra_references_in_every_writer_and_validation(self) -> None:
        """Every priority recipe plans steps the pinned engine's CLI accepts, each writer and validate on the pins."""
        for store_id in STAGE1_PRIORITY:
            with self.subTest(store_id):
                committed = load(store_id)
                steps = plan(committed)
                completes = store_id not in ("OGS-00016", "OGS-00027")
                record_check()
                self.assertEqual(committed.build["completion_state"], "reference_completed" if completes else "observed_only")
                record_check()
                self.assertEqual("complete" in [s.name for s in steps], completes)
                pinned = [s for s in steps if s.name in ("build", "complete", "validate", "completion-validate")]
                for step in pinned:
                    record_check()
                    self.assertEqual(step.argv[step.argv.index("--byte-genome") + 1], self.BYTE_GENOME, step.name)
                    self.assertEqual(step.argv[step.argv.index("--dbsnp") + 1], self.DBSNP, step.name)
                with tempfile.TemporaryDirectory() as stub_dir:
                    for step in steps:
                        parsed, _stubbed = argv_with_absent_host_inputs_stubbed(step, Path(stub_dir))
                        validate_step_argv_against_cli(self, parsed)

    def test_each_frozen_recipe_was_reference_completed_or_observed_only_by_ruling(self) -> None:
        """The frozen recipes are the 0.3.0 ones: OGS-00016 (META) and OGS-00027 were never completed."""
        for store_id in STAGE1_PRIORITY:
            with self.subTest(store_id):
                frozen = load_030(store_id)
                record_check()
                self.assertNotIn("byte-genome", frozen.build["build"].get("options") or {})
                expected = "observed_only" if store_id in ("OGS-00016", "OGS-00027") else "reference_completed"
                self.assertEqual(frozen.build["completion_state"], expected)


class TestPlanSingleIdRaggedReferenceCompleted(unittest.TestCase):
    """A Ragged release without `derived_from` completes its own Store, as a Dense one does (ADR 0037, #336).

    The fixture is OGS-00006's 0.3.0 bundle, which declared its
    `complete-ragged` block (#224); since #602 it is the frozen recipe
    (`load_030`), because the committed one is #566's 0.4.0 Observed-Only build. The golden's build phase was written by
    the planner before Ragged was admitted, as OGS-00006's observed-only plan,
    and its completion phase follows the bundle's own block: the UKB EUR panel
    root at 32 workers. `complete-ragged` builds the Top-Hit Index inline and a
    Ragged Store has no overview, so the completion phase is `complete`,
    validate and the check.
    """

    GOLDEN = REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00006-single-id-completed.json"
    LD_PANEL = "/data/opengwasdb/reference/ld"
    COMPLETE_BLOCK = {
        "command": "complete-ragged",
        "options": {"ld-panel": LD_PANEL, "ancestry": "EUR", "n-workers": 32},
    }

    def completed(self, complete: dict | None = None) -> Bundle:
        """OGS-00006's 0.3.0 recipe, or with another `complete` block in place of its own."""
        bundle = load_030("OGS-00006")
        if complete is None:
            return bundle
        return Bundle(
            store_id=bundle.store_id,
            root=bundle.root,
            release=bundle.release,
            build={**bundle.build, "complete": complete},
            analyses_path=bundle.analyses_path,
            sparse_regions_path=bundle.sparse_regions_path,
        )

    def test_the_committed_block_is_the_one_this_test_names(self) -> None:
        """The goldens follow the bundle, so a changed block is seen here first."""
        self.assertEqual(load_030("OGS-00006").build["complete"], self.COMPLETE_BLOCK)

    def test_both_phases_match_the_golden(self) -> None:
        """Build phase as today, then complete-ragged, validate and the check, which names the panel."""
        steps = plan(self.completed())
        assert_steps_match_golden(self, steps, self.GOLDEN)
        record_check()
        self.assertEqual(
            [s.name for s in steps if s.phase == "completion"],
            ["complete", "completion-clump", "completion-validate", "completion-observed-view-check"],
        )
        check = steps[-1]
        self.assertEqual(check.argv[check.argv.index("--ld-panel") + 1], self.LD_PANEL)
        self.assertEqual(check.argv[check.argv.index("--ancestry") + 1], "EUR")
        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_the_complete_step_passes_the_panel_id_and_the_check_does_not(self) -> None:
        """opengwasdb#327: `--ld-panel-id` rides on the `complete-*` step; `check-observed-view` has no such flag."""
        block = {
            "command": "complete-ragged",
            "options": {**self.COMPLETE_BLOCK["options"], "ld-panel-id": "ukb-eur-ld-panel"},
        }
        steps = plan(self.completed(block))
        record_check()
        complete = next(s for s in steps if s.name == "complete")
        self.assertEqual(complete.argv[complete.argv.index("--ld-panel-id") + 1], "ukb-eur-ld-panel")
        self.assertNotIn("--ld-panel-id", steps[-1].argv)
        for step in steps:
            validate_step_argv_against_cli(self, step)

    def test_the_build_phase_is_the_observed_only_plan(self) -> None:
        """What OGS-00006 planned before it declared completion is its build phase, step for step (ADR 0037, #305)."""
        steps = plan(self.completed())
        record_check()
        self.assertEqual([s for s in steps if s.phase == "build"], plan(build_phase_bundle(observed_only("OGS-00006"))))

    def test_the_check_renders_each_option_as_complete_does(self) -> None:
        """One renderer for both steps, whatever the key's spelling or the value's type (ADR 0023)."""
        steps = plan(
            self.completed({"command": "complete-ragged", "options": {"--ld-panel": self.LD_PANEL, "ancestry": ["EUR"]}})
        )
        record_check()
        complete = next(s for s in steps if s.name == "complete")
        check = steps[-1]
        self.assertEqual(complete.argv[-4:], ["--ld-panel", self.LD_PANEL, "--ancestry", "EUR"])
        output = check.argv.index("--output")
        self.assertEqual(check.argv[output - 4 : output], complete.argv[-4:])

    def test_the_pinned_runtime_takes_the_flag_only_where_it_is_planned(self) -> None:
        """The pinned engine is the one opengwas/opengwasdb#430 shipped, and only the build takes it (#459).

        `build-ragged-ssf --regions TABLE` is what writes the Store's
        `regions.tsv`; `complete-ragged` and `check-observed-view` read that file
        from the Store and declare no such option. Every planned argv below is
        handed to the pinned parser, so a plan that put the flag on either of
        them would fail here as an unknown option.
        """
        self.assertTrue(cli_takes_option(RAGGED_SSF_COMMAND, "regions"))
        record_check()
        for command_name in ("complete-ragged", OBSERVED_VIEW_CHECK_COMMAND):
            self.assertFalse(cli_takes_option(command_name, "regions"), command_name)
            record_check()
        steps = plan(self.completed())
        build = next(step for step in steps if step.name == "build")
        self.assertIn("--regions", build.argv)
        validate_step_argv_against_cli(self, build)

    def test_a_build_block_declaring_regions_is_refused(self) -> None:
        """The registry composes the flag from the bundle, so a recipe may not contradict it."""
        bundle = load_030("OGS-00006")
        with self.assertRaises(ValueError) as ctx:
            plan(
                replace(
                    bundle,
                    build={
                        **bundle.build,
                        "build": {
                            **(bundle.build.get("build") or {}),
                            "options": {"regions": "/elsewhere.tsv"},
                        },
                    },
                )
            )
        record_check()
        self.assertIn("regions", str(ctx.exception))
        self.assertIn("build.options", str(ctx.exception))

    def test_the_build_step_is_given_the_recorded_regions(self) -> None:
        """The build names the release's staged copy of the table, and lists it among its inputs (#459).

        opengwas/opengwasdb#430 has `build-ragged-ssf` read the table, validate
        it and keep it in the Store as `regions.tsv`, so completion reads it
        from there and takes no flag. The path is the staged one, under the
        artifact root, so the argv is the same from any checkout and the
        table's content reaches Snakemake.
        """
        steps = plan(self.completed())
        table = paths.regions_table_path("OGS-00006")
        record_check()
        self.assertIsNotNone(self.completed().sparse_regions_path)
        build = next(s for s in steps if s.name == "build")
        self.assertIn("--regions", build.argv)
        self.assertEqual(build.argv[build.argv.index("--regions") + 1], str(table))
        self.assertIn(table, build.inputs)
        record_check()

    def test_the_completion_and_its_check_are_given_no_regions(self) -> None:
        """Completion reads the Store's `regions.tsv`; neither command takes a table (#459).

        opengwas/opengwasdb#430 reads it from the source Store, and the
        completed Store carries it forward, so a completion-time flag would be
        a second source of the same fact.
        """
        steps = plan(self.completed())
        record_check()
        for step in steps:
            if step.phase != "completion":
                continue
            self.assertNotIn("--regions", step.argv, step.name)
            self.assertNotIn(paths.regions_table_path("OGS-00006"), step.inputs, step.name)

    def test_the_build_phase_is_given_the_recorded_regions_as_the_observed_only_plan(self) -> None:
        """The completion only changes the completion phase: the build is the observed-only one (#305, #459)."""
        record_check()
        self.assertEqual(
            [s for s in plan(self.completed()) if s.phase == "build"],
            plan(build_phase_bundle(observed_only("OGS-00006"))),
        )

    def test_a_bundle_with_no_recorded_regions_is_planned_as_before(self) -> None:
        """OGS-00002 carries none, so it is given no `--regions` and its golden is unchanged (#459)."""
        loaded = load("OGS-00002")
        steps = plan(loaded)
        assert_steps_match_golden(
            self, steps, REPO_ROOT / "tests" / "plan" / "golden" / "OGS-00002.json"
        )
        self.assertIsNone(loaded.sparse_regions_path)
        for step in steps:
            self.assertNotIn("--regions", step.argv, step.name)
        record_check()

    def test_a_complete_block_without_the_panel_or_the_ancestry_is_refused(self) -> None:
        """Each is refused by name, so the check is never planned without it.

        The check rebuilds the regions completion retained from the panel, and
        refuses a Ragged pair without it. Neither `complete-ragged` nor the
        check needs the ancestry: the registry requires it declared, so a
        silent `EUR` default cannot complete a non-EUR Store against the wrong
        panel, and the check cross-checks it against the completed Store's
        record.
        """
        for missing in ("ld-panel", "ancestry"):
            for options in (
                {key: value for key, value in self.COMPLETE_BLOCK["options"].items() if key != missing},
                {**self.COMPLETE_BLOCK["options"], missing: None},
            ):
                with self.subTest(missing=missing, options=options):
                    with self.assertRaises(ValueError) as ctx:
                        plan(self.completed({"command": "complete-ragged", "options": options}))
                    record_check()
                    self.assertIn(f"declares no '{missing}'", str(ctx.exception))


class TestValidateWorkerCount(unittest.TestCase):
    """`validate` is planned with the worker count the release declares (stores#358).

    The engine's `validate --n-workers N` (opengwasdb#315) spreads the Dense band
    pass across forked workers and reports the same at any N. The planner takes N
    from the declared build options, `complete.options` first for a completion
    phase, and renders no flag where the release declares none (the engine's own
    default of one worker is then what runs).
    """

    def _with_build_options(self, store_id: str, **options: object) -> Bundle:
        bundle = load(store_id)
        build = dict(bundle.build)
        build["build"] = {**build["build"], "options": {**build["build"].get("options", {}), **options}}
        return replace(bundle, build=build)

    def _validate_argv(self, steps: list[Step], name: str = "validate") -> list[str]:
        return next(step.argv for step in steps if step.name == name)

    def test_validate_takes_the_declared_build_worker_count(self) -> None:
        store_p = "/data/opengwasdb/stores-0.4.0/OGS-00003/store.opengwasdb"
        argv = self._validate_argv(plan(load("OGS-00003")))
        record_check()
        self.assertEqual(argv, ["opengwasdb", "validate", store_p, "--format", "json", "--n-workers", "10"])

    def test_the_worker_count_follows_the_declaration(self) -> None:
        argv = self._validate_argv(plan(self._with_build_options("OGS-00003", **{"n-workers": 3})))
        record_check()
        self.assertEqual(argv[-2:], ["--n-workers", "3"])
        record_check()
        self.assertEqual(argv.count("--n-workers"), 1)

    def test_a_release_declaring_no_worker_count_plans_no_flag(self) -> None:
        bundle = load("OGS-00003")
        options = {key: value for key, value in bundle.build["build"]["options"].items() if key != "n-workers"}
        build = {**bundle.build, "build": {**bundle.build["build"], "options": options}}
        argv = self._validate_argv(plan(replace(bundle, build=build)))
        record_check()
        self.assertEqual(argv[-2:], ["--format", "json"])

    def test_every_committed_validate_step_carries_its_releases_worker_count(self) -> None:
        for store_id in EARLY_REGISTERED:
            bundle = load(store_id)
            declared = (bundle.build.get("build") or {}).get("options", {}).get("n-workers")
            for step in plan(bundle):
                if step.name != "validate":
                    continue
                with self.subTest(store_id):
                    record_check()
                    if declared is None:
                        self.assertNotIn("--n-workers", step.argv)
                    else:
                        # Read by flag: a 0.4.0 validate names the CPRA references after the count (#602).
                        self.assertEqual(step.argv.count("--n-workers"), 1)
                        self.assertEqual(step.argv[step.argv.index("--n-workers") + 1], str(declared))

    def test_the_completion_validate_takes_the_complete_blocks_count_else_the_builds(self) -> None:
        # OGS-00011's 0.3.0 recipe, which declared its completion (`load_030`, #602).
        bundle = load_030("OGS-00011")
        record_check()
        self.assertEqual(bundle.build["complete"]["options"]["n-workers"], 24)
        argv = self._validate_argv(plan(bundle), "completion-validate")
        record_check()
        self.assertEqual(without_ld_stores(argv)[-2:], ["--n-workers", "24"])
        build = {**bundle.build, "complete": {**bundle.build["complete"], "options": {
            **bundle.build["complete"]["options"], "n-workers": 5}}}
        steps = plan(replace(bundle, build=build))
        record_check()
        self.assertEqual(without_ld_stores(self._validate_argv(steps, "completion-validate"))[-2:], ["--n-workers", "5"])
        record_check()
        self.assertEqual(without_ld_stores(self._validate_argv(steps, "validate"))[-2:], ["--n-workers", "10"])
        options = {k: v for k, v in bundle.build["complete"]["options"].items() if k != "n-workers"}
        steps = plan(replace(bundle, build={**bundle.build, "complete": {**bundle.build["complete"], "options": options}}))
        record_check()
        self.assertEqual(
            without_ld_stores(self._validate_argv(steps, "completion-validate"))[-2:], ["--n-workers", "10"],
            "falls back to the build's own count",
        )

    def test_a_non_positive_or_non_integer_count_is_refused(self) -> None:
        for bad in (0, -2, "many", True, 2.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    plan(self._with_build_options("OGS-00003", **{"n-workers": bad}))
                record_check()

    def test_the_pinned_cli_reads_the_planned_validate_argv(self) -> None:
        for store_id in ("OGS-00003", "OGS-00004", "OGS-00006", "OGS-00011"):
            for step in plan(load(store_id)):
                if step.name.endswith("validate"):
                    with self.subTest(store_id, step=step.name):
                        record_check()
                        validate_step_argv_against_cli(self, step)


class TestDenseBuildMeetsTopHits(unittest.TestCase):
    """A Dense build meets its declared `top_hits` itself (stores#357, opengwasdb#312).

    `build-dense-vcf` writes the Top-Hit Index inline, proven identical to the
    standalone rebuild (opengwasdb#312), so a declared `top_hits` plans no
    standalone step after it, as for completion and Hybrid builds. Ragged plans
    are unchanged. #357's amendment criterion, a standalone command for an
    existing Store, is met as before #357: `opengwasdb build-dense-top-hits
    --n-workers N <store>` run by hand, since the release workflow refuses any
    re-run over a published release.
    """

    def _with_post(self, store_id: str, **post: object) -> Bundle:
        bundle = load(store_id)
        return replace(bundle, build={**bundle.build, "post": {**bundle.build.get("post", {}), **post}})

    def test_a_dense_plan_carries_no_standalone_top_hit_step(self) -> None:
        for store_id in ("OGS-00003", "OGS-00008", "OGS-00009", "OGS-00016"):
            bundle = load(store_id)
            if (bundle.build.get("post") or {}).get("top_hits") is not True:
                continue
            with self.subTest(store_id):
                names = [step.name for step in plan(bundle)]
                record_check()
                self.assertNotIn("top-hits", names)
                record_check()
                self.assertFalse(any("build-dense-top-hits" in step.argv for step in plan(bundle)))

    def test_the_build_is_still_followed_by_the_other_post_steps(self) -> None:
        record_check()
        self.assertEqual(
            [step.name for step in plan(load("OGS-00003"))],
            ["build", "rho", "indexed-subset-hm3", "overview", "validate"],
        )

    def test_a_single_id_dense_completion_plans_no_standalone_step_in_either_phase(self) -> None:
        bundle = load("OGS-00003")
        build = {**bundle.build, "completion_state": "reference_completed", "complete": {
            "command": "complete-dense", "options": {"ld-panel": "/data/opengwasdb/reference/ld", "n-workers": 16}}}
        names = [step.name for step in plan(replace(bundle, build=build))]
        record_check()
        self.assertNotIn("top-hits", names)
        record_check()
        self.assertNotIn("completion-top-hits", names)

    def test_ragged_plans_are_unchanged_and_the_ragged_command_takes_no_worker_count(self) -> None:
        # OGS-00006's 0.3.0 recipe declared top_hits; its 0.4.0 one does not (`load_030`, #602).
        for store_id in ("OGS-00006", "OGS-00007"):
            steps = plan(load_030(store_id) if store_id in STAGE1_PRIORITY else load(store_id))
            with self.subTest(store_id):
                record_check()
                self.assertIn("top-hits", [step.name for step in steps])
                record_check()
                self.assertTrue(any(step.argv[1] == "build-ragged-top-hits" for step in steps))
        bundle = load("OGS-00007")
        build = dict(bundle.build)
        build["build"] = {**build["build"], "options": {**build["build"].get("options", {}), "n-workers": 8}}
        step = next(s for s in plan(replace(bundle, build=build)) if s.name == "top-hits")
        record_check()
        self.assertEqual(len(step.argv), 3, "a declared count must not reach a command that takes none")
        validate_step_argv_against_cli(self, step)

    def test_hybrid_plans_are_unchanged(self) -> None:
        for store_id in ("OGS-00004", "OGS-00011"):
            with self.subTest(store_id):
                record_check()
                self.assertNotIn("top-hits", [step.name for step in plan(load(store_id))])
        with self.assertRaises(ValueError):
            plan(self._with_post("OGS-00004", top_hits=True))
        record_check()

    def test_the_standalone_dense_command_is_one_the_pinned_cli_takes_with_a_worker_count(self) -> None:
        """What the docs tell an operator to run by hand: `build-dense-top-hits --n-workers N <store>`."""
        record_check()
        self.assertTrue(cli_takes_option("build-dense-top-hits", "n-workers"))

    def test_post_steps_are_not_what_amendment_compares(self) -> None:
        """`top-hits` is a re-runnable post step, so `amendment.py` never compares it (ADR 0034)."""
        from ogstores import amendment

        record_check()
        self.assertNotIn("top-hits", amendment.STORE_WRITING_STEPS)

    def test_post_values_are_true_or_false_and_nothing_else(self) -> None:
        for store_id in ("OGS-00003", "OGS-00006", "OGS-00004"):
            for key in ("top_hits", "top-hits"):
                for bad in (0, 1, 0.0, 1.0, None, "rebuild", "yes please", 2, ["rebuild"]):
                    with self.subTest(store_id=store_id, key=key, bad=bad):
                        bundle = load(store_id)
                        post = {**bundle.build.get("post", {})}
                        post.pop("top_hits", None)
                        post.pop("top-hits", None)
                        post[key] = bad
                        with self.assertRaisesRegex(ValueError, "post.top_hits"):
                            plan(replace(bundle, build={**bundle.build, "post": post}))
                        record_check()

    def test_ragged_top_hits_accepts_booleans_and_omission(self) -> None:
        bundle = load("OGS-00006")
        post = {key: value for key, value in bundle.build.get("post", {}).items()
                if key not in ("top_hits", "top-hits")}
        for key in ("top_hits", "top-hits"):
            for value in (True, False):
                with self.subTest(key=key, value=value):
                    steps = plan(replace(bundle, build={**bundle.build, "post": {**post, key: value}}))
                    self.assertEqual("top-hits" in [step.name for step in steps], value)
                    record_check()
        self.assertNotIn("top-hits", [step.name for step in plan(replace(bundle, build={**bundle.build, "post": post}))])
        record_check()


class TestBuildManifestSeam(unittest.TestCase):
    """plan() points every build-phase command at the derived build manifest (ADR 0025)."""

    def test_build_commands_consume_derived_manifest_not_bundle_audit_table(self) -> None:
        for sid in ("OGS-00001", "OGS-00003", "OGS-00004", "OGS-00005", "OGS-00006", "OGS-00007"):
            b = load(sid)
            build_step = plan(b)[0]
            expected = paths.build_manifest_path(sid)
            record_check()
            self.assertNotEqual(b.analyses_path, expected)
            self.assertNotIn(str(b.analyses_path), build_step.argv)
            self.assertIn(str(expected), build_step.argv)
            self.assertIn(expected, build_step.inputs)
            if "--analyses" in build_step.argv:
                idx = build_step.argv.index("--analyses")
                self.assertEqual(build_step.argv[idx + 1], str(expected))

    def test_completion_commands_consume_no_analyses_manifest(self) -> None:
        for step in plan(load("OGS-00002")):
            record_check()
            self.assertFalse(any(p.name == "analyses.tsv" for p in step.inputs))
            self.assertNotIn("work/analyses.tsv", " ".join(step.argv))


class TestAdmissionRecord(unittest.TestCase):
    """Every build names its Association Admission record at the Store's final path (#428).

    opengwasdb#357 (ADR 0072) makes `--admission-record DIR` required on every
    builder, with no default beside the destination, because a default would
    follow the staged `store.opengwasdb.partial` that publication renames.
    """

    def _committed_bundles(self) -> list[Bundle]:
        return [load(d.name) for d in sorted((REPO_ROOT / "stores").glob("OGS-*"))]

    def test_every_committed_build_step_names_the_record_beside_the_final_store(self) -> None:
        commands: set[str] = set()
        for b in self._committed_bundles():
            for step in plan(b):
                if step.phase != "build" or step.name != "build":
                    continue
                expected = str(paths.admission_record_path(b.store_id))
                record_check()
                self.assertEqual(expected, str(paths.store_path(b.store_id)) + ".admission")
                self.assertEqual(step.argv.count("--admission-record"), 1, b.store_id)
                self.assertEqual(step.argv[step.argv.index("--admission-record") + 1], expected, b.store_id)
                self.assertNotIn(".partial", expected)
                commands.add(step.argv[1])
        # Fixtures meaningful: the committed registry builds through all four builders plan() knows.
        record_check()
        self.assertEqual(commands, {"build-dense-vcf", "build-hybrid", "build-ragged-ssf", "build-ragged-besd"})

    def test_staging_rewrites_the_store_and_leaves_the_record_at_the_final_path(self) -> None:
        """Only the Store is staged: the record is named for where the Store is published."""
        from ogstores import run

        for store_id in ("OGS-00001", "OGS-00003", "OGS-00004", "OGS-00006"):
            build_step = plan(load(store_id))[0]
            staged = run.rewrite_argv_for_staging(build_step, store_id)
            record_check()
            self.assertIn(str(paths.partial_store_path(store_id)), staged)
            self.assertEqual(
                staged[staged.index("--admission-record") + 1],
                str(paths.admission_record_path(store_id)),
            )

    def test_a_recipe_may_not_set_the_record(self) -> None:
        """The CLI takes the last value it is given, so a recipe's flag would move the record unseen."""
        base = load("OGS-00003")
        for options in (
            {"admission-record": "/elsewhere"},
            {"--admission-record": "/elsewhere"},
            {"admission-record=/elsewhere": True},
        ):
            build = {**base.build, "build": {**base.build["build"], "options": {**base.build["build"]["options"], **options}}}
            with self.subTest(options=options):
                with self.assertRaisesRegex(ValueError, "admission-record"):
                    plan(replace(base, build=build))
                record_check()


class TestArtifactRootConfiguration(unittest.TestCase):
    """The Build Recipe carries no artifact root; plan() renders the configured one (issue #126)."""

    def _bundle(self) -> Bundle:
        return Bundle(
            store_id="OGS-00071",
            root=Path("stores/OGS-00071"),
            release={
                "store_id": "OGS-00071",
                "family": "configured-root-family",
                "status": "accepted",
            },
            build={
                "store_id": "OGS-00071",
                "layout": "dense",
                "completion_state": "observed_only",
                "build": {"command": "build-dense-vcf", "options": {}},
                "post": {"top_hits": False, "rho": False, "overview": False, "validate": True},
                # A stray block from an old bundle must never win over configuration.
                "artifacts": {"root": "/should/be/ignored"},
            },
            analyses_path=Path("stores/OGS-00071/analyses.tsv"),
        )

    def test_planner_ignores_build_recipe_artifact_root(self) -> None:
        """A stray artifacts.root in build.yaml is not consulted; plan() uses the passed root."""
        steps = plan(self._bundle())
        record_check()
        self.assertEqual(
            steps[0].outputs,
            [paths.DEFAULT_ARTIFACT_ROOT / "OGS-00071" / "store.opengwasdb"],
        )
        self.assertEqual(
            steps[0].inputs,
            [paths.DEFAULT_ARTIFACT_ROOT / "OGS-00071" / "work" / "analyses.tsv"],
        )

    def test_configured_override_changes_rendered_command_line(self) -> None:
        """Overriding the artifact root changes the rendered argv, not just the declared paths."""
        default_steps = plan(self._bundle())
        overridden_steps = plan(self._bundle(), artifact_root="/configured/stores")
        default_store = str(paths.DEFAULT_ARTIFACT_ROOT / "OGS-00071" / "store.opengwasdb")
        record_check()
        self.assertIn(default_store, default_steps[0].argv)
        self.assertNotIn(default_store, overridden_steps[0].argv)
        self.assertIn("/configured/stores/OGS-00071/store.opengwasdb", overridden_steps[0].argv)
        self.assertNotEqual(default_steps[0].argv, overridden_steps[0].argv)


class TestColumnMapPlan(unittest.TestCase):
    """plan() composes `--column-map` from the Build Recipe's binding (#292, opengwasdb ADR 0063).

    A built-in map goes by name; a carried one by the copy staged under the
    release's work directory, which the first step lists as an input. The flag
    reaches every applicable build command, the variant-reference pre-stage
    included, and no completion command.
    """

    SHA = "ab" * 32

    def bundle(
        self,
        *,
        layout: str = "dense",
        command: str = "build-dense-vcf",
        binding: dict | None = None,
        root: str = "stores/OGS-00093",
        variant_reference: dict | None = None,
        build_options: dict | None = None,
        store_id: str = "OGS-00093",
    ) -> Bundle:
        options = {"source-reader-capability": "opengwasdb.column-map", **(build_options or {})}
        block: dict = {"command": command, "options": options}
        if variant_reference is not None:
            options["variant-reference"] = "/ref/panel.txt"
            block["variant_reference"] = variant_reference
        build: dict = {
            "store_id": store_id,
            "layout": layout,
            "completion_state": "observed_only",
            "build": block,
            "post": {"top_hits": False, "rho": False, "overview": False, "validate": False},
        }
        if binding is not None:
            build["column_map"] = binding
        return Bundle(
            store_id=store_id,
            root=Path(root),
            release={"store_id": store_id, "status": "accepted", "association_coverage": "gwas"},
            build=build,
            analyses_path=Path(root) / "analyses.tsv",
        )

    CARRIED = {"name": "mvp-map", "sha256": SHA, "file": "mvp-map.toml"}
    #: The built-in's checksum, from the file the pinned package ships.
    BUILTIN = {
        "name": "gwas-ssf",
        "sha256": hashlib.sha256(
            importlib.resources.files("opengwasdb.readers").joinpath("column_maps/gwas-ssf.toml").read_bytes()
        ).hexdigest(),
    }

    @staticmethod
    def value(step: Step) -> str:
        return step.argv[step.argv.index("--column-map") + 1]

    def test_a_built_in_map_is_passed_by_name_on_a_dense_build(self) -> None:
        steps = plan(self.bundle(binding=self.BUILTIN), artifact_root="/art")
        record_check()
        self.assertEqual([s.name for s in steps], ["build"])
        self.assertEqual(self.value(steps[0]), "gwas-ssf")
        self.assertEqual(steps[0].inputs, [paths.build_manifest_path("OGS-00093", root="/art")])

    def test_a_carried_map_is_passed_as_its_staged_copy_and_is_a_step_input(self) -> None:
        staged = Path("/art/OGS-00093/work/column_maps/mvp-map.toml")
        steps = plan(self.bundle(binding=self.CARRIED), artifact_root="/art")
        record_check()
        self.assertEqual(self.value(steps[0]), str(staged))
        self.assertEqual(paths.column_map_path("OGS-00093", "mvp-map.toml", root="/art"), staged)
        self.assertIn(staged, steps[0].inputs)

    def test_the_planned_argv_does_not_depend_on_where_the_bundle_is_checked_out(self) -> None:
        """Re-planning from another checkout is not argv drift (`amendment._phase_changes`)."""
        here = plan(self.bundle(binding=self.CARRIED, root="/a/checkout/stores/OGS-00093"), artifact_root="/art")
        there = plan(self.bundle(binding=self.CARRIED, root="/b/work/312/checkout/stores/OGS-00093"), artifact_root="/art")
        record_check()
        self.assertEqual([s.argv for s in here], [s.argv for s in there])

    def test_planning_a_built_in_map_opens_no_file_even_with_a_cold_cache(self) -> None:
        """ADR 0031: the built-in's packaged checksum is `check()`'s to verify, never `plan()`'s."""
        import ogstores.bundle as bundle_module

        bundle_module._builtin_column_maps.cache_clear()
        bundle = self.bundle(binding=self.BUILTIN)
        with mock.patch.object(Path, "open", side_effect=AssertionError("plan() opened a file")), \
                mock.patch.object(builtins, "open", side_effect=AssertionError("plan() opened a file")):
            steps = plan(bundle, artifact_root="/art")
        record_check()
        self.assertEqual(self.value(steps[0]), "gwas-ssf")

    def test_a_hybrid_build_takes_the_map_too(self) -> None:
        steps = plan(self.bundle(layout="hybrid", command="build-hybrid", binding=self.BUILTIN))
        record_check()
        self.assertEqual(self.value(steps[0]), "gwas-ssf")

    def test_the_variant_reference_pre_stage_reads_through_the_same_map(self) -> None:
        for layout, command in (("dense", "build-dense-vcf"), ("hybrid", "build-hybrid")):
            with self.subTest(layout=layout):
                steps = plan(
                    self.bundle(
                        layout=layout, command=command, binding=self.CARRIED,
                        variant_reference={"output": "/ref/panel.txt"},
                    ),
                    artifact_root="/art",
                )
                record_check()
                self.assertEqual([s.name for s in steps], ["variant-reference", "build"])
                self.assertEqual(steps[0].argv[1], "extract-variant-reference")
                self.assertEqual(self.value(steps[0]), self.value(steps[1]))
                self.assertIn(paths.column_map_path("OGS-00093", "mvp-map.toml", root="/art"), steps[0].inputs)

    def test_a_cpra_builds_pre_stage_names_the_builds_references(self) -> None:
        """#593: extraction against a CPRA build needs the build's Byte Genome and dbSNP table,
        and the build refuses an artifact made against another."""
        refs = {"byte-genome": "/ref/g.bytes", "dbsnp": "/ref/dbsnp"}
        steps = plan(
            self.bundle(
                binding=self.CARRIED, variant_reference={"output": "/ref/panel.txt"}, build_options=refs
            ),
            artifact_root="/art",
        )
        record_check()
        extract, build = steps
        for flag, value in refs.items():
            self.assertEqual(extract.argv[extract.argv.index(f"--{flag}") + 1], value)
            self.assertEqual(build.argv[build.argv.index(f"--{flag}") + 1], value)
            self.assertIn(Path(value), extract.inputs)

    def test_a_pre_stage_may_repeat_the_builds_references_but_not_differ(self) -> None:
        refs = {"byte-genome": "/ref/g.bytes", "dbsnp": "/ref/dbsnp"}
        same = self.bundle(
            binding=self.CARRIED, build_options=refs,
            variant_reference={"output": "/ref/panel.txt", "options": {"dbsnp": "/ref/dbsnp"}},
        )
        extract = plan(same, artifact_root="/art")[0]
        record_check()
        self.assertEqual(extract.argv.count("--dbsnp"), 1)
        other = self.bundle(
            binding=self.CARRIED, build_options=refs,
            variant_reference={"output": "/ref/panel.txt", "options": {"dbsnp": "/ref/other"}},
        )
        with self.assertRaisesRegex(ValueError, r"variant_reference.options .*dbsnp"):
            plan(other, artifact_root="/art")

    def test_every_planned_argv_parses_against_the_real_cli(self) -> None:
        for binding in (self.BUILTIN, self.CARRIED):
            for step in plan(
                self.bundle(binding=binding, variant_reference={"output": "/ref/panel.txt"}), artifact_root="/art"
            ):
                validate_step_argv_against_cli(self, step)

    def test_a_bundle_that_binds_no_map_plans_no_flag(self) -> None:
        for step in plan(self.bundle(binding=None, build_options={"source-reader-capability": "opengwasdb.gwas-ssf"})):
            record_check()
            self.assertNotIn("--column-map", step.argv)

    def test_a_command_that_takes_no_map_is_refused_not_silently_unmapped(self) -> None:
        bundle = self.bundle(layout="ragged", command="build-ragged-ssf", binding=self.BUILTIN)
        with self.assertRaisesRegex(ValueError, "binds Column Map 'gwas-ssf', but 'build-ragged-ssf' reads no source"):
            plan(bundle)

    def test_the_completion_phase_takes_none(self) -> None:
        """A single-id release's completion reads a Store, not sources."""
        base = self.bundle(binding=self.BUILTIN)
        build = {
            **base.build,
            "completion_state": "reference_completed",
            "complete": {"command": "complete-dense", "options": {"ancestry": "EUR"}},
        }
        steps = plan(replace(base, build=build), artifact_root="/art")
        record_check()
        phases = {s.phase for s in steps}
        self.assertEqual(phases, {"build", "completion"})
        for step in steps:
            self.assertEqual("--column-map" in step.argv, step.phase == "build" and step.name == "build")

    def test_variant_reference_options_may_not_pass_the_flag(self) -> None:
        bundle = self.bundle(
            binding=self.CARRIED,
            variant_reference={"output": "/ref/panel.txt", "options": {"column-map": "elsewhere.toml"}},
        )
        with self.assertRaisesRegex(ValueError, r"variant_reference.options must not set \['column-map'\]"):
            plan(bundle)

    def test_a_malformed_binding_is_refused_not_composed(self) -> None:
        with self.assertRaisesRegex(ValueError, "OGS-00093: .*name must be a non-empty string"):
            plan(self.bundle(binding={"name": "", "sha256": self.SHA, "file": "x.toml"}))


class TestPostDefaults(unittest.TestCase):
    """Post-processing keys constant across every Release are defaults (issue #128)."""

    def _bundle(self, post: dict, store_id: str = "OGS-00072") -> Bundle:
        return Bundle(
            store_id=store_id,
            root=Path("stores") / store_id,
            release={"store_id": store_id, "family": "defaults-family", "status": "accepted"},
            build={
                "store_id": store_id,
                "layout": "dense",
                "completion_state": "observed_only",
                "build": {"command": "build-dense-vcf", "options": {}},
                "post": post,
            },
            analyses_path=Path("stores") / store_id / "analyses.tsv",
        )

    def test_default_values(self) -> None:
        """Only rho and validate are defaults; top_hits and overview are not."""
        record_check()
        self.assertEqual(POST_DEFAULTS, {"rho": False, "clumps": False, "validate": True})

    def test_absence_falls_back_to_defaults(self) -> None:
        """A recipe that omits rho/validate still plans validate and no rho."""
        steps = plan(self._bundle({"top_hits": False, "overview": False}))
        record_check()
        self.assertEqual([s.name for s in steps], ["build", "validate"])

    def test_explicit_value_overrides_default(self) -> None:
        """A recipe that states rho: true and validate: false wins over the defaults."""
        steps = plan(
            self._bundle({"top_hits": False, "overview": False, "rho": True, "validate": False})
        )
        record_check()
        self.assertEqual([s.name for s in steps], ["build", "rho"])
        record_check()
        self.assertNotIn("validate", [s.name for s in steps])

    def test_committed_recipes_omit_defaulted_keys(self) -> None:
        """All committed Build Recipes carry only the per-release choices in post.

        The priority Stores (OGS-00006, OGS-00009) declare Rho and Clumps for #601.
        """
        for sid in (s for s in EARLY_REGISTERED if s not in STAGE1_PRIORITY):
            post = load(sid).build.get("post") or {}
            record_check()
            # OGS-00003 (#514) declares rho; every other recipe leaves rho to the
            # default (RHO_BUNDLES), and none declares clumps since #602.
            expected_keys = {"top_hits", "overview"} | ({"rho"} if sid in RHO_BUNDLES else set())
            self.assertEqual(set(post), expected_keys, f"{sid} post keys")
            record_check()
            if sid not in RHO_BUNDLES:
                self.assertNotIn("rho", post)
            record_check()
            self.assertNotIn("validate", post)

    def test_frozen_030_recipes_declare_and_plan_their_clumps(self) -> None:
        """OGS-00006's and OGS-00009's 0.3.0 recipes declared Clumps (and Rho for OGS-00009); the planner follows them.

        Their committed 0.4.0 recipes declare neither until #601 (#602), so the rule
        the committed recipes held until then is held here on the frozen ones.
        """
        for sid in sorted(FROZEN_030_CLUMP_BUNDLES):
            with self.subTest(sid):
                bundle = load_030(sid)
                post = bundle.build["post"]
                record_check()
                self.assertEqual(
                    set(post),
                    {"top_hits", "overview", "clumps", "ld_stores"} | ({"rho"} if sid in FROZEN_030_RHO_BUNDLES else set()),
                )
                # Both complete their own Store, so Rho and Clumps run in the completion phase (ADR 0037, #606).
                phase = [s for s in plan(bundle) if s.phase == "completion"]
                names = [s.name for s in phase]
                record_check()
                self.assertIn("completion-clump", names)
                record_check()
                self.assertEqual("completion-rho" in names, sid in FROZEN_030_RHO_BUNDLES)
                if "completion-rho" in names:
                    record_check()
                    self.assertLess(names.index("completion-rho"), names.index("completion-clump"))
                pairs = [arg for ancestry, path in post["ld_stores"].items() for arg in ("--ld-store", f"{ancestry}={path}")]
                clump = phase[names.index("completion-clump")]
                record_check()
                self.assertEqual(clump.argv, ["opengwasdb", "clump", str(paths.store_path(sid, root=paths.DEFAULT_ARTIFACT_ROOT)), *pairs])
                record_check()
                self.assertEqual(phase[names.index("completion-validate")].argv[-len(pairs):], pairs)

    def test_committed_recipes_still_plan_validate_and_no_rho(self) -> None:
        """Removing the defaulted keys from the recipes did not change planned steps."""
        for sid in (s for s in EARLY_REGISTERED if s not in STAGE1_PRIORITY):
            names = [s.name for s in plan(load(sid))]
            record_check()
            self.assertIn("validate", names, f"{sid} still plans validate")
            record_check()
            if sid in RHO_BUNDLES:
                self.assertIn("rho", names, f"{sid} declares rho, so plans it")
            else:
                self.assertNotIn("rho", names, f"{sid} plans no rho")

    def test_ragged_releases_keep_overview_explicit_and_unplanned(self) -> None:
        """The four Ragged releases keep overview: false and plan no overview step."""
        for sid in ("OGS-00001", "OGS-00002", "OGS-00006", "OGS-00007"):
            b = load(sid)
            record_check()
            self.assertEqual((b.build.get("post") or {}).get("overview"), False)
            record_check()
            self.assertNotIn("overview", [s.name for s in plan(b)])


class TestVariantReferencePreStage(unittest.TestCase):
    """The optional variant-reference pre-build stage (#145/#147/#148)."""

    REF = "/root/reference/eur.variant-ref.tsv.gz"
    MANIFEST = Path("/root/OGS-00094/work/analyses.tsv")
    DENSE_GOLDEN = REPO_ROOT / "tests" / "plan" / "golden" / "dense_with_variant_reference.json"
    HYBRID_GOLDEN = REPO_ROOT / "tests" / "plan" / "golden" / "hybrid_with_variant_reference.json"

    def _bundle(
        self,
        *,
        layout: str = "dense",
        command: str = "build-dense-vcf",
        options: dict | None = None,
        declaration: object = None,
        post: dict | None = None,
    ) -> Bundle:
        build_block: dict[str, object] = {
            "command": command,
            "options": options if options is not None else {},
        }
        if declaration is not None:
            build_block["variant_reference"] = declaration
        return Bundle(
            store_id="OGS-00094",
            root=Path("stores/OGS-00094"),
            release={
                "store_id": "OGS-00094",
                "label": "variant-ref-test",
                "association_coverage": "gwas",
                "status": "accepted",
                "derived_from": None,
            },
            build={
                "store_id": "OGS-00094",
                "layout": layout,
                "completion_state": "observed_only",
                "build": build_block,
                "post": post
                if post is not None
                else {"top_hits": False, "overview": False, "validate": True},
            },
            analyses_path=Path("stores/OGS-00094/analyses.tsv"),
        )

    def _golden_bundle(
        self,
        store_id: str,
        layout: str,
        command: str,
        declaration: dict,
        options: dict,
        post: dict,
    ) -> Bundle:
        return Bundle(
            store_id=store_id,
            root=Path(f"stores/{store_id}"),
            release={
                "store_id": store_id,
                "label": f"variant-ref-{layout}",
                "association_coverage": "gwas",
                "status": "accepted",
                "derived_from": None,
            },
            build={
                "store_id": store_id,
                "layout": layout,
                "completion_state": "observed_only",
                "build": {
                    "command": command,
                    "options": options,
                    "variant_reference": declaration,
                },
                "post": post,
            },
            analyses_path=Path(f"stores/{store_id}/analyses.tsv"),
        )

    def test_dense_variant_reference_matches_golden(self) -> None:
        """A declaring dense recipe matches golden/dense_with_variant_reference.json."""
        ref = "/data/opengwasdb/stores-0.4.0/OGS-00094/work/variant-ref.tsv.gz"
        b = self._golden_bundle(
            "OGS-00094",
            "dense",
            "build-dense-vcf",
            {
                "output": ref,
                "options": {
                    "n-workers": 8,
                    "source-reader-capability": "opengwasdb.gwas-vcf",
                    "source-assembly": "hg38",
                },
            },
            {
                "variant-reference": ref,
                "source-reader-capability": "opengwasdb.gwas-vcf",
                "source-assembly": "hg38",
            },
            {"top_hits": False, "rho": False, "overview": False, "validate": True},
        )
        assert_steps_match_golden(self, plan(b), self.DENSE_GOLDEN)

    def test_hybrid_variant_reference_matches_golden(self) -> None:
        """A declaring hybrid recipe matches golden/hybrid_with_variant_reference.json."""
        ref = "/data/opengwasdb/stores-0.4.0/OGS-00095/work/panel-alids.txt"
        b = self._golden_bundle(
            "OGS-00095",
            "hybrid",
            "build-hybrid",
            {"path": ref, "options": {"n-workers": 4}},
            {
                "variant-reference": ref,
                "source-reader-capability": "opengwasdb.gwas-ssf",
                "source-assembly": "hg38",
            },
            {"top_hits": False, "overview": True, "validate": True},
        )
        assert_steps_match_golden(self, plan(b), self.HYBRID_GOLDEN)

    def test_undeclared_dense_and_hybrid_goldens_unchanged(self) -> None:
        """The undeclared dense/hybrid goldens still plan without a pre-stage."""
        for sid, golden in (("OGS-00003", "OGS-00003.json"), ("OGS-00004", "OGS-00004.json")):
            assert_steps_match_golden(
                self, plan(load(sid)), REPO_ROOT / "tests" / "plan" / "golden" / golden
            )
            self.assertNotIn("variant-reference", [s.name for s in plan(load(sid))])

    def test_dense_declared_pre_stage_precedes_build(self) -> None:
        """A dense declaration plans extraction first and feeds the build step."""
        b = self._bundle(
            options={"variant-reference": self.REF, "source-assembly": "hg38"},
            declaration={
                "output": self.REF,
                "options": {"n-workers": 8, "source-assembly": "hg38"},
            },
        )
        steps = plan(b, artifact_root="/root")
        record_check()
        self.assertEqual([s.name for s in steps], ["variant-reference", "build", "validate"])

        pre, build = steps[0], steps[1]
        self.assertEqual(
            pre.argv,
            [
                "opengwasdb",
                "extract-variant-reference",
                str(self.MANIFEST),
                "--output-path",
                self.REF,
                "--n-workers",
                "8",
                "--source-assembly",
                "hg38",
            ],
        )
        record_check()
        self.assertEqual(pre.inputs, [self.MANIFEST])
        record_check()
        self.assertEqual(pre.outputs, [Path(self.REF)])
        record_check()
        # The build step names the artifact among its inputs.
        self.assertIn(Path(self.REF), build.inputs)
        record_check()
        self.assertIn(self.MANIFEST, build.inputs)
        record_check()

        validate_step_argv_against_cli(self, pre)
        validate_step_argv_against_cli(self, build)

    def test_hybrid_declared_pre_stage_and_path_key(self) -> None:
        """A hybrid declaration also accepts the `path` key and keeps its post steps."""
        ref = "/root/reference/eur-alids.txt"
        b = self._bundle(
            layout="hybrid",
            command="build-hybrid",
            options={"variant-reference": ref},
            declaration={"path": ref},
            post={"top_hits": False, "overview": True, "validate": True},
        )
        steps = plan(b, artifact_root="/root")
        record_check()
        self.assertEqual(
            [s.name for s in steps],
            ["variant-reference", "build", "overview", "validate"],
        )
        self.assertEqual(steps[0].outputs, [Path(ref)])
        record_check()
        validate_step_argv_against_cli(self, steps[0])

    def test_string_shorthand_declaration(self) -> None:
        """A bare string destination is shorthand for {output: <string>}."""
        ref = "/root/reference/shorthand.tsv.gz"
        b = self._bundle(options={"variant-reference": ref}, declaration=ref)
        steps = plan(b, artifact_root="/root")
        record_check()
        self.assertEqual(steps[0].name, "variant-reference")
        record_check()
        self.assertEqual(steps[0].outputs, [Path(ref)])
        record_check()

    def test_no_declaration_plans_no_pre_stage(self) -> None:
        """Declaring only the build option does not by itself plan extraction."""
        b = self._bundle(options={"variant-reference": self.REF})
        names = [s.name for s in plan(b, artifact_root="/root")]
        record_check()
        self.assertNotIn("variant-reference", names)
        record_check()

    def test_mismatched_destination_rejected(self) -> None:
        """A declaration whose destination disagrees with the build option is an error."""
        b = self._bundle(
            options={"variant-reference": "/root/a.tsv.gz"},
            declaration={"output": "/root/b.tsv.gz"},
        )
        with self.assertRaises(ValueError) as cm:
            plan(b, artifact_root="/root")
        record_check()
        self.assertIn("does not match", str(cm.exception))
        record_check()

    def test_missing_build_option_rejected(self) -> None:
        """A declaration without a matching build option is an error."""
        b = self._bundle(
            options={"source-assembly": "hg38"},
            declaration={"output": "/root/a.tsv.gz"},
        )
        with self.assertRaises(ValueError) as cm:
            plan(b, artifact_root="/root")
        record_check()
        self.assertIn("does not declare a 'variant-reference'", str(cm.exception))
        record_check()

    def test_unsupported_build_command_rejected(self) -> None:
        """A declaration on a build command without --variant-reference is an error."""
        ref = "/root/a.tsv.gz"
        b = self._bundle(
            layout="ragged",
            command="build-ragged-ssf",
            options={"variant-reference": ref},
            declaration={"output": ref},
        )
        with self.assertRaises(ValueError) as cm:
            plan(b, artifact_root="/root")
        record_check()
        self.assertIn("does not accept --variant-reference", str(cm.exception))
        record_check()

    def test_layout_command_mismatch_rejected(self) -> None:
        """A Dense build command on a Ragged layout is not a supported pairing."""
        ref = "/root/a.tsv.gz"
        b = self._bundle(
            layout="ragged",
            command="build-dense-vcf",
            options={"variant-reference": ref},
            declaration={"output": ref},
        )
        with self.assertRaises(ValueError) as cm:
            plan(b, artifact_root="/root")
        record_check()
        self.assertIn("does not accept --variant-reference", str(cm.exception))
        record_check()

    def test_completion_command_declaration_rejected(self) -> None:
        """A declaration under a completion block is rejected (unsupported command)."""
        ref = "/root/a.tsv.gz"
        b = Bundle(
            store_id="OGS-00094",
            root=Path("stores/OGS-00094"),
            release={
                "store_id": "OGS-00094",
                "label": "variant-ref-completed",
                "association_coverage": "gwas",
                "status": "accepted",
                "derived_from": "OGS-00093",
            },
            build={
                "store_id": "OGS-00094",
                "layout": "dense",
                "completion_state": "reference_completed",
                "complete": {
                    "command": "complete-dense",
                    "options": {"variant-reference": ref, "ld-panel": "/root/ld"},
                    "variant_reference": {"output": ref},
                },
                "post": {"top_hits": False, "overview": False, "validate": True},
            },
            analyses_path=Path("stores/OGS-00094/analyses.tsv"),
        )
        with self.assertRaises(ValueError):
            plan(b, artifact_root="/root")
        record_check()

    def test_declared_plan_is_pure(self) -> None:
        """plan() with a declaration performs no filesystem existence checks."""

        def forbidden_io(*args, **kwargs):
            raise AssertionError(f"Forbidden I/O called with args={args}, kwargs={kwargs}")

        b = self._bundle(
            options={"variant-reference": self.REF},
            declaration={"output": self.REF, "options": {"n-workers": 4}},
        )
        with mock.patch("builtins.open", side_effect=forbidden_io):
            with mock.patch.object(Path, "open", side_effect=forbidden_io):
                with mock.patch.object(Path, "exists", side_effect=forbidden_io):
                    with mock.patch.object(Path, "is_file", side_effect=forbidden_io):
                        with mock.patch.object(Path, "is_dir", side_effect=forbidden_io):
                            with mock.patch.object(Path, "stat", side_effect=forbidden_io):
                                with mock.patch("os.path.exists", side_effect=forbidden_io):
                                    with mock.patch("os.stat", side_effect=forbidden_io):
                                        steps = plan(b, artifact_root="/root")
                                        record_check()
                                        self.assertEqual(steps[0].name, "variant-reference")
                                        record_check()


class TestIndexedSubsets(unittest.TestCase):
    """Optional named Indexed Variant Subset declarations (stores #209).

    `plan()` is pure: it validates declarations from the bundle dict and emits
    one `build-indexed-subset` Step per declaration, before overview and
    validate, without opening the resource or the variant list.
    """

    VARIANT_LIST = "/data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.alid.txt"
    CHECKSUM = "4a7c82aa625a006ff437dcaa2769b00e056413d54c72e98f7378327c69513398"

    def _bundle(
        self,
        *,
        layout: str = "dense",
        completion_state: str = "observed_only",
        command: str = "build-dense-vcf",
        post: dict | None = None,
        indexed_subsets: object = None,
        derived_from: str | None = None,
    ) -> Bundle:
        build: dict = {
            "store_id": "OGS-00090",
            "layout": layout,
            "completion_state": completion_state,
            (
                "complete" if completion_state == "reference_completed" else "build"
            ): {"command": command, "options": {}},
            "post": post
            if post is not None
            else {"top_hits": False, "rho": False, "overview": True, "validate": True},
        }
        if indexed_subsets is not None:
            build["indexed_subsets"] = indexed_subsets
        return Bundle(
            store_id="OGS-00090",
            root=Path("stores/OGS-00090"),
            release={
                "store_id": "OGS-00090",
                "label": "fixture",
                "association_coverage": "gwas",
                "status": "accepted",
                "derived_from": derived_from,
            },
            build=build,
            analyses_path=Path("stores/OGS-00090/analyses.tsv"),
        )

    def _declaration(self, name: str = "hm3") -> dict:
        return {
            "name": name,
            "resource_id": "hapmap3-hg38",
            "variant_list": self.VARIANT_LIST,
            "reference_assembly": "GRCh38",
        }

    def test_no_declaration_plan_is_unchanged(self) -> None:
        """Absent and empty declarations leave the command/step sequence identical."""
        base = plan(self._bundle(), artifact_root="/AR")
        empty = plan(self._bundle(indexed_subsets=[]), artifact_root="/AR")
        record_check()
        self.assertEqual(base, empty)
        record_check()
        self.assertNotIn("indexed-subset", [s.name for s in base])

    def test_dense_declaration_builds_before_overview_and_validate(self) -> None:
        steps = plan(self._bundle(indexed_subsets=[self._declaration()]), artifact_root="/AR")
        record_check()
        self.assertEqual(
            [s.name for s in steps],
            ["build", "indexed-subset-hm3", "overview", "validate"],
        )
        store_p = Path("/AR/OGS-00090/store.opengwasdb")
        record_check()
        self.assertEqual(
            steps[1],
            Step(
                name="indexed-subset-hm3",
                argv=[
                    "opengwasdb",
                    "build-indexed-subset",
                    str(store_p),
                    "hm3",
                    "--variant-list",
                    self.VARIANT_LIST,
                    "--reference-assembly",
                    "GRCh38",
                ],
                inputs=[store_p, Path(self.VARIANT_LIST)],
                outputs=[store_p],
            ),
        )

    def test_multiple_subsets_keep_declaration_order(self) -> None:
        steps = plan(
            self._bundle(
                indexed_subsets=[
                    self._declaration("hm3"),
                    self._declaration("hm3-alt"),
                    self._declaration("eur"),
                ]
            ),
            artifact_root="/AR",
        )
        record_check()
        self.assertEqual(
            [s.name for s in steps],
            [
                "build",
                "indexed-subset-hm3",
                "indexed-subset-hm3-alt",
                "indexed-subset-eur",
                "overview",
                "validate",
            ],
        )

    def test_subset_precedes_validate_when_overview_is_off(self) -> None:
        post = {"top_hits": False, "rho": False, "overview": False, "validate": True}
        steps = plan(
            self._bundle(post=post, indexed_subsets=[self._declaration()]),
            artifact_root="/AR",
        )
        record_check()
        self.assertEqual(
            [s.name for s in steps], ["build", "indexed-subset-hm3", "validate"]
        )

    def test_checksum_and_options_flow_without_changing_required_argv(self) -> None:
        declaration = {
            **self._declaration(),
            "checksum": self.CHECKSUM,
            "options": {"band-cells": 65536000, "quiet": True},
        }
        steps = plan(self._bundle(indexed_subsets=[declaration]), artifact_root="/AR")
        subset = next(s for s in steps if s.name == "indexed-subset-hm3")
        record_check()
        self.assertEqual(
            subset.argv[-3:], ["--band-cells", "65536000", "--quiet"]
        )
        record_check()
        self.assertNotIn(self.CHECKSUM, subset.argv)

    def test_a_declaration_without_options_plans_the_same_argv_as_before(self) -> None:
        """No `options` key leaves the subset command line exactly as #209 planned it."""
        steps = plan(self._bundle(indexed_subsets=[self._declaration()]), artifact_root="/AR")
        subset = next(s for s in steps if s.name == "indexed-subset-hm3")
        record_check()
        self.assertEqual(
            subset.argv,
            [
                "opengwasdb",
                "build-indexed-subset",
                "/AR/OGS-00090/store.opengwasdb",
                "hm3",
                "--variant-list",
                self.VARIANT_LIST,
                "--reference-assembly",
                "GRCh38",
            ],
        )

    def test_a_declared_subset_policy_is_passed_through_as_a_flag(self) -> None:
        """A declaration carries command options verbatim, as ADR 0023 renders them (#225)."""
        declaration = {**self._declaration(), "options": {"overflow-only": "skip"}}
        steps = plan(self._bundle(indexed_subsets=[declaration]), artifact_root="/AR")
        subset = next(s for s in steps if s.name == "indexed-subset-hm3")
        record_check()
        self.assertEqual(subset.argv[-2:], ["--overflow-only", "skip"])
        record_check()
        self.assertEqual(
            subset.argv[:-2],
            [
                "opengwasdb",
                "build-indexed-subset",
                "/AR/OGS-00090/store.opengwasdb",
                "hm3",
                "--variant-list",
                self.VARIANT_LIST,
                "--reference-assembly",
                "GRCh38",
            ],
        )

    def test_hybrid_and_reference_completed_are_supported(self) -> None:
        hybrid = plan(
            self._bundle(
                layout="hybrid",
                command="build-hybrid",
                indexed_subsets=[self._declaration()],
            ),
            artifact_root="/AR",
        )
        record_check()
        self.assertIn("indexed-subset-hm3", [s.name for s in hybrid])

        completed = plan(
            self._bundle(
                layout="dense",
                completion_state="reference_completed",
                command="complete-dense",
                derived_from="OGS-00001",
                indexed_subsets=[self._declaration()],
            ),
            artifact_root="/AR",
        )
        record_check()
        self.assertEqual(
            [s.name for s in completed],
            ["complete", "indexed-subset-hm3", "overview", "validate"],
        )

    def test_ragged_declaration_is_rejected_not_dropped(self) -> None:
        ragged = self._bundle(
            layout="ragged",
            command="build-ragged-ssf",
            post={"top_hits": False, "rho": False, "overview": False, "validate": True},
            indexed_subsets=[self._declaration()],
        )
        with self.assertRaises(ValueError) as ctx:
            plan(ragged, artifact_root="/AR")
        record_check()
        self.assertIn("indexed_subsets", str(ctx.exception))
        with self.assertRaises(ValueError):
            indexed_subset_declarations(ragged)
        record_check()

    def test_malformed_declarations_are_rejected(self) -> None:
        bad_entries: list[object] = [
            "not-a-list",
            ["not-a-mapping"],
            [{k: v for k, v in self._declaration().items() if k != "resource_id"}],
            [{k: v for k, v in self._declaration().items() if k != "variant_list"}],
            [{k: v for k, v in self._declaration().items() if k != "reference_assembly"}],
            [{**self._declaration(), "name": "../escape"}],
            [{**self._declaration(), "name": "bad name"}],
            [self._declaration("dup"), self._declaration("dup")],
            [{**self._declaration(), "checksum": "nothex"}],
            [{**self._declaration(), "options": ["not", "a", "mapping"]}],
            [{**self._declaration(), "options": {"variant-list": "/evil"}}],
            [{**self._declaration(), "options": {"--reference-assembly": "hg19"}}],
            [{**self._declaration(), "options": {"overflow-only": {"policy": "skip"}}}],
            [{**self._declaration(), "options": {"overflow-only": None}}],
            [{**self._declaration(), "options": {"overflow-only": []}}],
        ]
        for entry in bad_entries:
            with self.assertRaises(ValueError):
                indexed_subset_declarations(self._bundle(indexed_subsets=entry))
            record_check()

    def test_explicit_null_declaration_is_rejected(self) -> None:
        """`indexed_subsets: null` is malformed, not silently "omitted" (#209 review)."""
        b = self._bundle()
        b.build["indexed_subsets"] = None
        with self.assertRaises(ValueError):
            indexed_subset_declarations(b)
        record_check()
        with self.assertRaises(ValueError):
            plan(b, artifact_root="/AR")
        record_check()

    def test_planner_is_pure_with_declarations(self) -> None:
        """plan() reads no resource: no open/stat/exists under tripwires."""
        declaration = {**self._declaration(), "checksum": self.CHECKSUM}
        b = self._bundle(indexed_subsets=[declaration])

        def forbidden_io(*args, **kwargs):
            raise AssertionError(f"Forbidden I/O called with args={args}, kwargs={kwargs}")

        with mock.patch("builtins.open", side_effect=forbidden_io):
            with mock.patch.object(Path, "open", side_effect=forbidden_io):
                with mock.patch.object(Path, "exists", side_effect=forbidden_io):
                    with mock.patch.object(Path, "is_file", side_effect=forbidden_io):
                        with mock.patch.object(Path, "is_dir", side_effect=forbidden_io):
                            with mock.patch.object(Path, "stat", side_effect=forbidden_io):
                                with mock.patch("os.path.exists", side_effect=forbidden_io):
                                    with mock.patch("os.stat", side_effect=forbidden_io):
                                        steps = plan(b, artifact_root="/AR")
                                        record_check()
                                        self.assertIn(
                                            "indexed-subset-hm3",
                                            [s.name for s in steps],
                                        )
                                        record_check()

    def test_committed_ragged_bundles_declare_no_subsets(self) -> None:
        """Ragged-only committed releases plan no subset step (#211 parity).

        The eight Dense-component bundles now declare `hm3`; their plans are
        asserted by tests/hm3-migration/test_hm3_migration.py and the updated
        OGS-00003/04/05 goldens.
        """
        for store_id in (
            "OGS-00001",
            "OGS-00002",
            "OGS-00006",
            "OGS-00007",
        ):
            names = [s.name for s in plan(load(store_id))]
            record_check()
            self.assertFalse(
                any(n.startswith("indexed-subset-") for n in names), store_id
            )


class TestCurrentFormatRuntimeCompatibility(unittest.TestCase):
    """The #218 pin bump's effects on the existing command assembly (#197/#247/#252).

    The format-0.2.0 builders changed the inner-chunk defaults and made the
    Ragged/Overflow `by_variant/` index part of the format contract. Neither
    changes the planned command assembly: the index is written inline by the
    builder, and no committed Build Recipe passes an inner-chunk option. These
    assertions keep a future recipe from reintroducing `--chunk-analyses 1000`
    (which cannot tile the fixed 1,024-Analysis shard) or a redundant index step.
    """

    INNER_CHUNK_KEYS = {"chunk-analyses", "chunk_analyses", "chunk-variants", "chunk_variants"}

    def _committed_option_dicts(self):
        for bundle_dir in sorted((REPO_ROOT / "stores").glob("OGS-*")):
            bundle = load(bundle_dir.name)
            for section in ("build", "complete"):
                block = bundle.build.get(section)
                if isinstance(block, dict) and isinstance(block.get("options"), dict):
                    yield bundle_dir.name, section, block["options"]

    def test_no_committed_recipe_passes_an_inner_chunk_option(self) -> None:
        offenders = {
            f"{store_id}.{section}": sorted(set(options) & self.INNER_CHUNK_KEYS)
            for store_id, section, options in self._committed_option_dicts()
            if set(options) & self.INNER_CHUNK_KEYS
        }
        record_check()
        self.assertEqual(
            offenders,
            {},
            "Committed recipes must take the pinned runtime's inner-chunk defaults "
            "(1000, 64); passing an inner chunk that does not tile the fixed shard is "
            "refused by the builder (#218/#247).",
        )

    def test_ragged_and_hybrid_plan_no_variant_index_step(self) -> None:
        # The Ragged/Overflow by_variant/ index is written inline by the 0.2.0
        # builders and required by validate (#252/#268), so the registry must not
        # plan a separate build-variant-index step for a fresh build.
        for store_id in ("OGS-00004", "OGS-00006"):
            names = [step.name for step in plan(load(store_id))]
            record_check()
            self.assertNotIn("variant-index", names)
            self.assertNotIn("build-variant-index", [step.argv[1] for step in plan(load(store_id))])


def main() -> None:
    # Every TestCase in this module, so a new class cannot be left out of the run.
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    if not result.wasSuccessful():
        sys.exit(1)
    print(f"ALL {n_checks} CHECKS PASSED")


if __name__ == "__main__":
    main()
