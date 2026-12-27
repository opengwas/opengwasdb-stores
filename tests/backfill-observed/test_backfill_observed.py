#!/usr/bin/env python3
"""`ogstores.backfill_observed` on a fixture registry and Artifact Root (#502).

1. It fills `store_bytes`, `has_hm3`, `has_rho` and `n_top_hits` in each
   `built` or `validated` record, and changes no other line of the file: the
   parsed documents are equal but for those keys, and so is the text once their
   lines are dropped.
2. A second run changes no byte.
3. `--dry-run` writes nothing, in the registry or under the Artifact Root.
4. A real run writes nothing under the Artifact Root.
5. A bundle whose Store is not under the Artifact Root is reported by name as
   missing and left alone. A record with no `observed` block, and a bundle with
   no built Store, are skipped. A Store with no register record reports
   `has_hm3`/`has_rho` as null, and a recipe with no Rho step `has_rho` null.
6. A record holding a key twice, a Store fact carrying a comment, and an edit
   that would change another key are refused, and the file keeps every byte.

Run from the repository root:
    pixi run -e dev python3 tests/backfill-observed/test_backfill_observed.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from ogstores import backfill_observed, paths, run
from ogstores import store_info as store_info_module

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
NEW_KEYS: tuple[str, ...] = ("format_version", "store_bytes", "has_hm3", "has_rho", "n_top_hits")

HM3 = {
    "name": "hm3",
    "resource_id": "hapmap3-hg38",
    "variant_list": "/refs/hm3.grch38.alid.txt",
    "reference_assembly": "GRCh38",
}

# A register-shaped record from before #502, with blocks above and below
# `observed`, a list, a nested mapping and a comment, so a careless edit shows.
VALIDATION_TEMPLATE = """\
status: passed
validated_at: '2026-10-01T00:00:00Z'
validator:
  name: opengwasdb validate
  version: opengwasdb@abc
build_environment:
  opengwasdb_version: 0.3.0
  opengwasdb_commit: abc
  engines:
  - opengwasdb_commit: abc
    steps:
    - build
    - validate
observed:
  format_version: null
  n_analyses: 2
  n_variants: 1000
  n_associations: null
  store_bytes: null
  build_elapsed_s: 12.5
  validate_status: passed
  rsid_conflicts:
    policy: drop
    n_keys: 0
checks:
  store: passed
# a reviewer's note
warnings:
- 'kept: as written'
errors: []
"""


def write_bundle(
    registry: Path,
    store_id: str,
    *,
    status: str = "validated",
    post: dict[str, Any] | None = None,
    indexed_subsets: list[dict[str, Any]] | None = None,
    validation: str | None = VALIDATION_TEMPLATE,
) -> None:
    root = registry / store_id
    root.mkdir(parents=True)
    release = {
        "store_id": store_id,
        "label": f"label-{store_id.lower()}",
        "status": status,
        "association_coverage": "gwas",
        "created_at": "2026-08-18T08:51:59Z",
        "description": "fixture",
        "source_snapshot_id": "snap",
    }
    build: dict[str, Any] = {
        "store_id": store_id,
        "layout": "dense",
        "completion_state": "observed_only",
        "build": {"command": "build-dense-vcf", "options": {"source-assembly": "hg38"}},
        "post": post or {"top_hits": False, "rho": False, "overview": True, "validate": True},
    }
    if indexed_subsets is not None:
        build["indexed_subsets"] = indexed_subsets
    (root / "release.yaml").write_text(yaml.safe_dump(release), encoding="utf-8")
    (root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
    (root / "analyses.tsv").write_text("analysis_id\tsource_file\na1\tf1.vcf.gz\na2\tf2.vcf.gz\n", encoding="utf-8")
    if validation is not None:
        (root / "validation.yaml").write_text(validation, encoding="utf-8")


def write_records(artifact_root: Path, store_id: str, steps: dict[str, bool]) -> None:
    for step, succeeded in steps.items():
        run.write_record_atomically(
            {"step": step, "store_id": store_id, "success": succeeded, "exit_code": 0 if succeeded else 1},
            paths.record_path(store_id, step, root=artifact_root),
        )


def write_store(artifact_root: Path, store_id: str, files: dict[str, bytes]) -> int:
    store = paths.store_path(store_id, root=artifact_root)
    for relative, content in files.items():
        (store / relative).parent.mkdir(parents=True, exist_ok=True)
        (store / relative).write_bytes(content)
    return sum(len(content) for content in files.values())


def tree(root: Path) -> dict[str, tuple[int, int, bytes]]:
    """Every file under `root` with its size, mtime and bytes."""
    return {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns, path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def without_store_facts(text: str) -> str:
    """The text with the Store-fact lines (and a nested value's lines) dropped."""
    kept, skipping = [], False
    for line in text.splitlines(keepends=True):
        key = line.strip().split(":", 1)[0]
        if line.startswith("  ") and not line.startswith("   ") and key in NEW_KEYS:
            skipping = True
            continue
        if skipping and line.startswith("    "):
            continue
        skipping = False
        kept.append(line)
    return "".join(kept)


class BackfillTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="backfill_observed_"))
        self.registry = self.tmp / "stores"
        self.artifact_root = self.tmp / "artifacts"
        self.registry.mkdir()
        self.artifact_root.mkdir()

        # Everything built: HM3 and Rho planned, both records passed.
        write_bundle(
            self.registry, "OGS-00041",
            post={"top_hits": True, "rho": True, "overview": True, "validate": True},
            indexed_subsets=[HM3],
        )
        write_records(self.artifact_root, "OGS-00041",
                      {"build": True, "rho": True, "indexed-subset-hm3": True, "register": True})
        self.bytes_41 = write_store(self.artifact_root, "OGS-00041", {
            "manifest.json": b'{"store_id": "OGS-00041"}',
            "data.zarr/beta/c/0/0": bytes(range(256)) * 9,
            "variants.tsv.gz": b"v" * 1234,
        })
        # Neither declared, and registered.
        write_bundle(self.registry, "OGS-00042", status="built")
        write_records(self.artifact_root, "OGS-00042", {"build": True, "register": True})
        self.bytes_42 = write_store(self.artifact_root, "OGS-00042", {"manifest.json": b"{}" * 50})
        # HM3 declared, but no register record says which steps built the Store.
        write_bundle(self.registry, "OGS-00043", indexed_subsets=[HM3])
        self.bytes_43 = write_store(self.artifact_root, "OGS-00043", {"manifest.json": b"{}"})
        # Skipped: a legacy record with no `observed` block, and a candidate.
        write_bundle(self.registry, "OGS-00044",
                     validation="status: passed\nchecks:\n  schema: passed\nwarnings: []\n")
        write_store(self.artifact_root, "OGS-00044", {"manifest.json": b"{}"})
        write_bundle(self.registry, "OGS-00045", status="candidate")
        # Registered, but its Store is gone from the Artifact Root (OGS-00022's case).
        write_bundle(self.registry, "OGS-00046")
        write_records(self.artifact_root, "OGS-00046", {"build": True, "register": True})

        # `opengwasdb info`, stubbed: every Store is format 0.2.3 but OGS-00043's.
        def info(argv: Any) -> subprocess.CompletedProcess[str]:
            version = "0.2.0" if "OGS-00043" in argv[2] else "0.2.3"
            return subprocess.CompletedProcess(argv, 0, json.dumps({"format_version": version}), "")

        patcher = patch.object(store_info_module, "_default_runner", info)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def arguments(self, *extra: str) -> list[str]:
        return ["--registry-root", str(self.registry), "--artifact-root", str(self.artifact_root), *extra]

    def backfill(self, *extra: str) -> str:
        """Run the tool in this process and return what it printed."""
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            status = backfill_observed.main(self.arguments(*extra))
        self.assertEqual(status, 0, printed.getvalue())
        return printed.getvalue()

    def record(self, store_id: str) -> str:
        return (self.registry / store_id / "validation.yaml").read_text(encoding="utf-8")

    def test_fills_the_store_facts_and_changes_nothing_else(self) -> None:
        before = {
            store_id: self.record(store_id)
            for store_id in ("OGS-00041", "OGS-00042", "OGS-00043", "OGS-00044", "OGS-00046")
        }

        printed = self.backfill()

        expected = {
            "OGS-00041": {"format_version": "0.2.3", "store_bytes": self.bytes_41, "has_hm3": True, "has_rho": True, "n_top_hits": None},
            "OGS-00042": {"format_version": "0.2.3", "store_bytes": self.bytes_42, "has_hm3": False, "has_rho": None, "n_top_hits": None},
            "OGS-00043": {"format_version": "0.2.0", "store_bytes": self.bytes_43, "has_hm3": None, "has_rho": None, "n_top_hits": None},
        }
        for store_id, facts in expected.items():
            after_text = self.record(store_id)
            after, original = yaml.safe_load(after_text), yaml.safe_load(before[store_id])
            self.assertEqual({key: after["observed"][key] for key in NEW_KEYS}, facts, store_id)
            for document in (after, original):
                for key in NEW_KEYS:
                    document["observed"].pop(key, None)
            self.assertEqual(after, original, f"{store_id}: a key other than the Store facts changed")
            self.assertEqual(
                without_store_facts(after_text), without_store_facts(before[store_id]),
                f"{store_id}: a line other than the Store facts changed",
            )
            # The Store facts keep register's order, after `store_bytes`.
            observed_keys = list(yaml.safe_load(after_text)["observed"])
            index = observed_keys.index("store_bytes")
            self.assertEqual(observed_keys[index:index + 4], list(NEW_KEYS[1:]))
        self.assertEqual(self.record("OGS-00044"), before["OGS-00044"], "no observed block: skipped")
        self.assertEqual(self.record("OGS-00046"), before["OGS-00046"], "no Store to measure: left alone")
        self.assertIn(
            "OGS-00046: missing (Store missing from the Artifact Root: "
            f"{paths.store_path('OGS-00046', root=self.artifact_root)})",
            printed,
        )
        self.assertIn("1 with the Store missing, 2 skipped, 0 refused", printed)
        self.assertEqual(self.record("OGS-00045"), VALIDATION_TEMPLATE, "a candidate is skipped")

    def test_a_failing_info_refuses_the_bundle_and_leaves_it(self) -> None:
        before = self.record("OGS-00042")

        def failing(argv: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 1, "", "cannot open")

        with patch.object(store_info_module, "_default_runner", failing):
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                status = backfill_observed.main(self.arguments())

        self.assertEqual(status, 1)
        self.assertIn("cannot open", printed.getvalue())
        self.assertEqual(self.record("OGS-00042"), before)

    def test_a_recorded_format_version_is_kept_when_info_agrees_and_refused_when_it_differs(self) -> None:
        agreeing = VALIDATION_TEMPLATE.replace("format_version: null", "format_version: 0.2.3")
        (self.registry / "OGS-00041" / "validation.yaml").write_text(agreeing, encoding="utf-8")
        disagreeing = VALIDATION_TEMPLATE.replace("format_version: null", "format_version: 0.1.0")
        (self.registry / "OGS-00042" / "validation.yaml").write_text(disagreeing, encoding="utf-8")

        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            status = backfill_observed.main(self.arguments())

        self.assertEqual(status, 1)
        self.assertEqual(
            yaml.safe_load(self.record("OGS-00041"))["observed"]["format_version"], "0.2.3"
        )
        self.assertEqual(self.record("OGS-00042"), disagreeing, "never overwritten")
        self.assertIn("OGS-00042: refuse", printed.getvalue())
        self.assertIn("'0.1.0'", printed.getvalue())
        self.assertIn("'0.2.3'", printed.getvalue())

    def test_completion_state_is_filled_from_info_and_a_disagreeing_one_refused(self) -> None:
        """A record written before #307 has none (OGS-00016, #525)."""
        recorded = VALIDATION_TEMPLATE.replace("  validate_status: passed\n", "  validate_status: passed\n  completion_state: reference_completed\n")
        (self.registry / "OGS-00042" / "validation.yaml").write_text(recorded, encoding="utf-8")

        def info(argv: Any) -> subprocess.CompletedProcess[str]:
            payload = {"format_version": "0.2.3", "completion_state": "observed_only"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        printed = io.StringIO()
        with patch.object(store_info_module, "_default_runner", info), contextlib.redirect_stdout(printed):
            status = backfill_observed.main(self.arguments())

        self.assertEqual(status, 1)
        self.assertEqual(yaml.safe_load(self.record("OGS-00041"))["observed"]["completion_state"], "observed_only")
        self.assertEqual(self.record("OGS-00042"), recorded, "never overwritten")
        self.assertIn("OGS-00042: refuse", printed.getvalue())
        self.assertIn("'reference_completed'", printed.getvalue())

    def test_a_second_run_changes_nothing(self) -> None:
        self.backfill()
        first = tree(self.registry)

        printed = self.backfill()

        self.assertEqual(tree(self.registry), first)
        self.assertIn("3 unchanged", printed)

    def test_dry_run_writes_nothing(self) -> None:
        """Run as the recorded command runs it, from the command line."""
        registry, artifacts = tree(self.registry), tree(self.artifact_root)

        # The command shells out to `opengwasdb info`: put a stub of it first on PATH.
        stub = self.tmp / "bin" / "opengwasdb"
        stub.parent.mkdir()
        stub.write_text('#!/bin/sh\necho \'{"format_version": "0.2.3"}\'\n', encoding="utf-8")
        stub.chmod(0o755)
        result = subprocess.run(
            [sys.executable, "-m", "ogstores.backfill_observed", *self.arguments("--dry-run")],
            capture_output=True, text=True, cwd=REPO_ROOT,
            env={**os.environ, "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}"},
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        self.assertEqual(tree(self.registry), registry)
        self.assertEqual(tree(self.artifact_root), artifacts)
        self.assertIn(f"OGS-00041: would write format_version: null -> \"0.2.3\"; store_bytes: null -> {self.bytes_41}", result.stdout)
        self.assertIn("has_hm3: (absent) -> true", result.stdout)
        self.assertIn("3 would write", result.stdout)
        self.assertIn("1 with the Store missing, 2 skipped", result.stdout)

    def test_writes_nothing_under_the_artifact_root(self) -> None:
        artifacts = tree(self.artifact_root)
        self.backfill()
        self.assertEqual(tree(self.artifact_root), artifacts)

    def test_a_record_already_filled_is_rewritten_in_place(self) -> None:
        """Facts already recorded, by `register` from #502 on, are replaced where they stand."""
        path = self.registry / "OGS-00041" / "validation.yaml"
        path.write_text(
            VALIDATION_TEMPLATE.replace(
                "  store_bytes: null\n",
                "  store_bytes: 1\n  has_hm3: false\n  has_rho: null\n  n_top_hits:\n    5e-08: 3\n",
            ),
            encoding="utf-8",
        )

        self.backfill()

        observed = yaml.safe_load(path.read_text(encoding="utf-8"))["observed"]
        self.assertEqual(
            {key: observed[key] for key in NEW_KEYS},
            {"format_version": "0.2.3", "store_bytes": self.bytes_41, "has_hm3": True,
             "has_rho": True, "n_top_hits": None},
        )
        self.assertEqual(
            without_store_facts(path.read_text(encoding="utf-8")), without_store_facts(VALIDATION_TEMPLATE)
        )

    def assert_refused(self, record: str, reason: str) -> None:
        """The tool exits 1, names the reason, and leaves the file byte for byte."""
        path = self.registry / "OGS-00041" / "validation.yaml"
        path.write_text(record, encoding="utf-8")
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            status = backfill_observed.main(self.arguments())
        self.assertEqual(status, 1, printed.getvalue())
        self.assertIn(f"OGS-00041: refuse ({reason}", printed.getvalue())
        self.assertEqual(path.read_bytes(), record.encode("utf-8"))

    def test_a_key_held_twice_is_refused(self) -> None:
        """PyYAML would keep the last of two keys, so the parsed comparison alone would pass it."""
        self.assert_refused(
            VALIDATION_TEMPLATE.replace("  store_bytes: null\n", "  store_bytes: null\n  store_bytes: 5\n"),
            "validation.yaml holds the key 'store_bytes' twice",
        )

    def test_a_store_fact_carrying_a_comment_is_refused(self) -> None:
        """Replacing the line would drop the comment, so the record is refused instead."""
        self.assert_refused(
            VALIDATION_TEMPLATE.replace("  store_bytes: null\n", "  store_bytes: null  # to be measured\n"),
            "`observed.store_bytes` carries a comment",
        )

    def test_an_edit_that_would_change_another_key_is_refused(self) -> None:
        """A column-0 comment ends the block the edit sees, so `store_bytes` after it would be written twice."""
        self.assert_refused(
            VALIDATION_TEMPLATE.replace("  store_bytes: null\n", "# measured below\n  store_bytes: null\n"),
            "validation.yaml holds the key 'store_bytes' twice",
        )



def npy(values: list[int], *, shape: tuple[int, ...] | None = None) -> bytes:
    """A version 1.0 .npy file of little-endian uint32 `values`, written without numpy."""
    import struct
    shape = shape if shape is not None else (len(values),)
    header = "{'descr': '<u4', 'fortran_order': False, 'shape': %r, }" % (shape,)
    padding = 64 - (10 + len(header) + 1) % 64
    header = header + " " * padding + "\n"
    return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header.encode("latin1") + struct.pack(
        f"<{len(values)}I", *values)


CLUMPED_ANALYSES = (
    "analysis_id\tanalysis_index\tn_hits_5e8\tn_loci_5e8\tn_unclumped_5e8\n"
    "a1\t0\t9\t3\t1\n"
    "a2\t1\t0\t\t\n"
    "a3\t2\t4\t2\t0\n"
)


class ReleaseFactsTest(unittest.TestCase):
    """`ogstores.release_facts.measure`: what a release holds, from its tree and its own tables (#643).

    The variant axis is the position sidecar's length, read from its header; the Rho Matrix, the HM3 subset
    and the Clumps are directories, seen by `stat`; the Clump counts are the engine's own totals over the
    clumped Analyses in the release's `analyses.tsv`. What the tree cannot say is left out, never guessed.
    """

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="release_facts_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = self.tmp / "store.opengwasdb"

    def put(self, files: dict[str, bytes | str | None]) -> None:
        for relative, content in files.items():
            target = self.store / relative
            if content is None:
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)

    def measure(self) -> dict[str, Any]:
        from ogstores import release_facts
        return release_facts.measure(self.store)

    def test_a_completed_dense_release_reports_its_own_axis_and_what_it_holds(self) -> None:
        self.put({"variant_position.npy": npy([100, 200, 300, 400, 500]),
                  "data.zarr/rho": None, "data.zarr/indexed_subsets/hm3": None,
                  "data.zarr/top_hits/p_5e_08/clumps": None, "analyses.tsv": CLUMPED_ANALYSES})
        self.assertEqual(self.measure(), {"n_variants": 5, "has_hm3": True, "has_rho": True, "has_clumps": True,
                                          "n_loci_5e8": 5, "n_unclumped_5e8": 1})

    def test_a_hybrid_holds_its_post_step_outputs_under_its_dense_component(self) -> None:
        self.put({"variant_position.npy": npy([1, 2, 3]), "dense/variant_position.npy": npy([1, 2]),
                  "dense/data.zarr/rho": None, "dense/data.zarr/indexed_subsets/hm3": None,
                  "dense/data.zarr/top_hits/p_5e_08/clumps": None, "analyses.tsv": CLUMPED_ANALYSES})
        self.assertEqual(self.measure(), {"n_variants": 3, "has_hm3": True, "has_rho": True, "has_clumps": True,
                                          "n_loci_5e8": 5, "n_unclumped_5e8": 1})

    def test_a_release_without_them_holds_none_and_its_counts_are_null(self) -> None:
        self.put({"variant_position.npy": npy([7]), "data.zarr/indexed_subsets/other": None,
                  "data.zarr/top_hits/p_5e_08/se": None, "analyses.tsv": CLUMPED_ANALYSES})
        self.assertEqual(self.measure(), {"n_variants": 1, "has_hm3": False, "has_rho": False, "has_clumps": False,
                                          "n_loci_5e8": None, "n_unclumped_5e8": None})

    def test_clumps_with_no_clumped_analysis_count_null_never_zero(self) -> None:
        """As the engine's `clump` reports it: a 0 would claim the Store has no locus."""
        self.put({"variant_position.npy": npy([7]), "data.zarr/top_hits/p_5e_08/clumps": None,
                  "analyses.tsv": "analysis_id\tn_loci_5e8\tn_unclumped_5e8\na1\t\t\n"})
        facts = self.measure()
        self.assertEqual((facts["has_clumps"], facts["n_loci_5e8"], facts["n_unclumped_5e8"]), (True, None, None))

    def test_what_the_tree_cannot_say_is_left_out(self) -> None:
        """No position sidecar (a 0.2 Hybrid's), and Clumps with no count columns: not measured, so not written."""
        self.put({"data.zarr/top_hits/p_5e_08/clumps": None, "analyses.tsv": "analysis_id\tn_hits_5e8\na1\t3\n"})
        self.assertEqual(self.measure(), {"has_hm3": False, "has_rho": False, "has_clumps": True})

    def test_a_malformed_axis_or_count_is_refused(self) -> None:
        from ogstores import release_facts
        cases = {
            "not an npy file": {"variant_position.npy": b"not numpy"},
            "a 2-D axis": {"variant_position.npy": npy([1, 2, 3, 4], shape=(2, 2))},
            "a count that is not a count": {"variant_position.npy": npy([1]),
                                            "data.zarr/top_hits/p_5e_08/clumps": None,
                                            "analyses.tsv": "analysis_id\tn_loci_5e8\tn_unclumped_5e8\na1\t-1\t0\n"},
        }
        for name, files in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.store, ignore_errors=True)
                self.put(files)
                with self.assertRaises(release_facts.ReleaseFactError):
                    self.measure()

    def test_it_reads_no_plane(self) -> None:
        """Only the axis header and the Analysis table are opened: never a chunk, a shard or zarr metadata."""
        import builtins
        self.put({"variant_position.npy": npy(list(range(1000))), "data.zarr/rho/zarr.json": "{}",
                  "data.zarr/se/c/0/0": b"\0" * 64, "data.zarr/top_hits/p_5e_08/clumps/zarr.json": "{}",
                  "analyses.tsv": CLUMPED_ANALYSES})
        opened: list[str] = []
        real_open = builtins.open

        def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
            opened.append(str(file))
            return real_open(file, *args, **kwargs)

        with patch("builtins.open", spy), patch.object(Path, "open", lambda p, *a, **k: spy(p, *a, **k)):
            self.measure()
        self.assertEqual(sorted(Path(p).name for p in opened), ["analyses.tsv", "variant_position.npy"])


# A record a correction published: it names its release, and holds the facts it could not carry as null.
CORRECTED_TEMPLATE = VALIDATION_TEMPLATE.replace(
    "  n_variants: 1000\n", "  n_variants: 400\n").replace(
    "  store_bytes: null\n",
    "  store_bytes: 99\n  has_hm3: null\n  has_rho: null\n  has_clumps: null\n  n_loci_5e8: null\n"
    "  n_unclumped_5e8: null\n  n_top_hits: null\n").replace(
    "  validate_status: passed\n", "  validate_status: passed\n  completion_state: reference_completed\n"
    "  release_id: OGS-00041-s-20261227T203327Z\n")
RELEASE_FACTS = ("n_variants", "has_hm3", "has_rho", "has_clumps", "n_loci_5e8", "n_unclumped_5e8")


class ReleaseFactsBackfillTest(unittest.TestCase):
    """`backfill-observed --release-facts <id>...`: a correction's record gets the facts measured on its release (#643).

    It writes `n_variants` and the post-step facts, nothing else; refuses when the served release is not the
    one the record names, or the record names none; and a second run changes nothing.
    """

    RELEASE_ID = "OGS-00041-s-20261227T203327Z"
    tearDown = BackfillTest.tearDown
    arguments = BackfillTest.arguments
    record = BackfillTest.record

    def setUp(self) -> None:
        BackfillTest.setUp(self)  # type: ignore[arg-type]
        (self.registry / "OGS-00041" / "validation.yaml").write_text(CORRECTED_TEMPLATE, encoding="utf-8")
        write_store(self.artifact_root, "OGS-00041", {
            "variant_position.npy": npy([1, 2, 3, 4, 5, 6]), "analyses.tsv": CLUMPED_ANALYSES.encode(),
            "data.zarr/rho/zarr.json": b"{}", "data.zarr/indexed_subsets/hm3/zarr.json": b"{}",
            "data.zarr/top_hits/p_5e_08/clumps/zarr.json": b"{}"})
        self.served = self.RELEASE_ID

        def info(argv: Any) -> subprocess.CompletedProcess[str]:
            payload = {"format_version": "0.4.0", "release_id": self.served, "completion_state": "reference_completed",
                       "provenance": {"n_variants": 4}}
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        patcher = patch.object(store_info_module, "_default_runner", info)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_facts(self, *ids: str, expect: int = 0, dry_run: bool = False) -> str:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            status = backfill_observed.main(self.arguments("--release-facts", *ids, *(["--dry-run"] if dry_run else [])))
        self.assertEqual(status, expect, printed.getvalue())
        return printed.getvalue()

    def test_the_facts_are_measured_on_the_release_and_nothing_else_changes(self) -> None:
        others = {store_id: self.record(store_id) for store_id in ("OGS-00042", "OGS-00043")}
        printed = self.run_facts("OGS-00041")
        after_text = self.record("OGS-00041")
        after, before = yaml.safe_load(after_text), yaml.safe_load(CORRECTED_TEMPLATE)
        self.assertEqual({key: after["observed"][key] for key in RELEASE_FACTS},
                         {"n_variants": 6, "has_hm3": True, "has_rho": True, "has_clumps": True,
                          "n_loci_5e8": 5, "n_unclumped_5e8": 1})
        for document in (after, before):
            for key in RELEASE_FACTS:
                document["observed"].pop(key)
        self.assertEqual(after, before, "a key other than the release facts changed")
        changed = [line for line in after_text.splitlines() if line not in CORRECTED_TEMPLATE.splitlines()]
        self.assertEqual([line.split(":")[0].strip() for line in changed], list(RELEASE_FACTS))
        self.assertIn("OGS-00041: wrote n_variants: 400 -> 6; has_hm3: null -> true", printed)
        self.assertEqual({store_id: self.record(store_id) for store_id in others}, others, "only the named Store")

    def test_a_second_run_changes_nothing(self) -> None:
        self.run_facts("OGS-00041")
        first = tree(self.registry)
        printed = self.run_facts("OGS-00041")
        self.assertEqual(tree(self.registry), first)
        self.assertIn("OGS-00041: unchanged", printed)

    def test_dry_run_writes_nothing(self) -> None:
        registry, artifacts = tree(self.registry), tree(self.artifact_root)
        printed = self.run_facts("OGS-00041", dry_run=True)
        self.assertEqual((tree(self.registry), tree(self.artifact_root)), (registry, artifacts))
        self.assertIn("OGS-00041: would write n_variants: 400 -> 6", printed)

    def test_another_served_release_is_refused(self) -> None:
        self.served = "OGS-00041-s-20270101T000000Z"
        printed = self.run_facts("OGS-00041", expect=1)
        self.assertIn(f"OGS-00041: refuse (the record names release {self.RELEASE_ID!r} but "
                      f"{paths.store_path('OGS-00041', root=self.artifact_root)} serves "
                      "'OGS-00041-s-20270101T000000Z'", printed)
        self.assertEqual(self.record("OGS-00041"), CORRECTED_TEMPLATE)

    def test_a_record_that_names_no_release_is_refused(self) -> None:
        printed = self.run_facts("OGS-00042", expect=1)
        self.assertIn("OGS-00042: refuse (the record names no `observed.release_id`", printed)

    def test_a_store_id_with_no_bundle_is_refused(self) -> None:
        printed = self.run_facts("OGS-00099", expect=1)
        self.assertIn("OGS-00099: refuse (no Release Bundle", printed)

    def test_a_malformed_release_is_refused_and_the_record_kept(self) -> None:
        write_store(self.artifact_root, "OGS-00041", {"variant_position.npy": b"not numpy"})
        printed = self.run_facts("OGS-00041", expect=1)
        self.assertIn("OGS-00041: refuse (", printed)
        self.assertEqual(self.record("OGS-00041"), CORRECTED_TEMPLATE)


if __name__ == "__main__":
    unittest.main()
