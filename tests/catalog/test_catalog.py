#!/usr/bin/env python3
"""The Analysis Catalog generation entry point (#323, ADR 0039).

Fixture Release Bundles go into a temporary registry; the catalog is generated
into a temporary Artifact Root; the assertions are SQL on the produced database
and checks of the files under `catalog/`.

Run from the repository root:
    python3 tests/catalog/test_catalog.py
"""

from __future__ import annotations

import csv
import gzip
import json
import zlib
import math
import io
import contextlib
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from typing import Any

import yaml
import numpy as np
import zarr

from analysis_catalog import build as catalog_build
from analysis_catalog import __main__ as cli
from analysis_catalog import ancestry_estimates, coverage, descriptions, imputation, make_silhouettes, silhouettes, years
from analysis_catalog import policy as catalog_policy
from analysis_catalog import publish as catalog_publish
from analysis_catalog.columns import DDL
from analysis_catalog.errors import CatalogError
from analysis_catalog.policy import POLICY, RULES
from ogstores import bundle as release_bundle
from ogstores import licences, paths, register, run

SPEC = paths.REPO_ROOT / "docs" / "spec" / "analysis-catalog.md"
ADR = paths.REPO_ROOT / "docs" / "adr" / "0039-analysis-catalog.md"

REQUIRED_COLUMNS = (
    "analysis_id", "stored_effect_scale", "sample_size_kind", "sample_size_scope",
    "sample_size", "original_effect_scale", "original_sd_method",
    "assigned_ancestry", "ancestry_assignment_method", "checksum",
    "checksum_algorithm", "source_file",
)


def skip_summary(version_dir: Path) -> None:
    """The renderer of every test but the smoke render: the summary needs Quarto."""


def build_catalog(registry: Path, root: Path, **kwargs: Any) -> catalog_build.BuildResult:
    kwargs.setdefault("renderer", skip_summary)
    ensure_licence_tables(registry)
    return catalog_build.build_catalog(registry, root, **kwargs)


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


def analysis_row(analysis_id: str, **extra: str) -> dict[str, str]:
    row = {
        "analysis_id": analysis_id,
        "stored_effect_scale": "sd",
        "sample_size_kind": "total",
        "sample_size_scope": "analysis_level",
        "sample_size": "1000",
        "original_effect_scale": "sd",
        "original_sd_method": "declared_standardised",
        "assigned_ancestry": "EUR",
        "ancestry_assignment_method": "af_assigned",
        "checksum": "a" * 64,
        "checksum_algorithm": "sha256",
        "source_file": "/data/source/fixture.tsv",
    }
    row.update(extra)
    return row


def write_bundle(
    registry: Path,
    store_id: str,
    *,
    status: str = "validated",
    release: dict[str, Any] | None = None,
    n_analyses: Any = "match",
    rows: list[dict[str, str]] | None = None,
    validation: bool = True,
    observed_extra: dict[str, Any] | None = None,
    validation_status: str = "passed",
    layout: str = "dense",
    build: dict[str, Any] | None = None,
) -> None:
    root = registry / store_id
    root.mkdir(parents=True, exist_ok=True)
    ensure_licence_tables(registry)
    rows = rows if rows is not None else [analysis_row("A1"), analysis_row("A2")]
    release_data: dict[str, Any] = {
        "store_id": store_id,
        "label": f"label-{store_id}",
        "association_coverage": "gwas",
        "status": status,
        "access_posture": "public",
        "source_snapshot_id": "fixture-snapshot-v1",
        "derived_from": None,
        "created_at": "2026-09-17T00:00:00Z",
        "description": "Fixture Release Bundle",
        "generator": {"commands": ["fixtures/generate.py"]},
    }
    release_data.update(release or {})
    build_data = {
        "store_id": store_id,
        "layout": layout,
        # The coverage a layout can carry (#341, opengwasdb#298): only a Ragged
        # Store can hold anything but `gwas`, so a fixture that declares one is
        # a Ragged fixture, and `bundle.check()` refuses the mismatch otherwise.
        "completion_state": "observed_only",
        "build": {
            "command": "build-dense-vcf" if layout == "dense" else "build-ragged-ssf",
            "options": {},
        },
        "post": {"top_hits": False, "rho": False, "overview": layout == "dense", "validate": True},
    }
    build_data.update(build or {})
    (root / "release.yaml").write_text(yaml.safe_dump(release_data), encoding="utf-8")
    (root / "build.yaml").write_text(yaml.safe_dump(build_data), encoding="utf-8")
    write_manifest(root, rows)
    if validation:
        admitted = sum(1 for row in rows if row.get("exclude_from_build") != "true")
        observed: dict[str, Any] = {"n_variants": 5000, "n_associations": None}
        if n_analyses != "absent":
            observed["n_analyses"] = admitted if n_analyses == "match" else n_analyses
        observed.update(observed_extra or {})
        (root / "validation.yaml").write_text(yaml.safe_dump({
            "status": validation_status,
            "validated_at": "2026-10-01T00:00:00Z",
            "build_environment": {"opengwasdb_version": "0.3.0"},
            "observed": observed,
        }), encoding="utf-8")


def write_manifest(root: Path, rows: list[dict[str, str]]) -> None:
    columns = list(REQUIRED_COLUMNS)
    for row in rows:
        columns += [name for name in row if name not in columns]
    lines = ["\t".join(columns)]
    lines += ["\t".join(row.get(name, "") for name in columns) for row in rows]
    (root / "analyses.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")


BUILT_ANALYSIS_COLUMNS = (
    "completion_observed_maf_floor", "completion_n_below_floor_total", "observed_maf_floor",
    "n_loci_5e8", "n_unclumped_5e8",
)


def write_store_analyses(
    artifact_root: Path,
    store_id: str,
    rows: list[dict[str, str]],
    *,
    columns: tuple[str, ...] = BUILT_ANALYSIS_COLUMNS,
) -> Path:
    """Write the per-Analysis measurements of a fixture's built Store Release."""
    path = paths.store_path(store_id, root=artifact_root) / "analyses.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["analysis_id", *columns]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    (path.parent / "manifest.json").write_text(json.dumps({"release_id": store_id}), encoding="utf-8")
    return path


def query(artifact_root: Path, sql: str, *args: Any) -> list[tuple]:
    connection = sqlite3.connect(artifact_root / "catalog" / "current" / "catalog.sqlite")
    try:
        return connection.execute(sql, args).fetchall()
    finally:
        connection.close()


def query_plan(artifact_root: Path, sql: str, *args: Any) -> str:
    """`EXPLAIN QUERY PLAN` of `sql`, one step per `|`."""
    return " | ".join(row[3] for row in query(artifact_root, "EXPLAIN QUERY PLAN " + sql, *args))


def snapshot(root: Path) -> list[tuple[str, int, int]]:
    """Every path under `root` with its mtime and size: what a no-op leaves alone."""
    found = []
    for path in sorted(root.rglob("*")):
        stat = path.lstat()
        found.append((str(path.relative_to(root)), stat.st_mtime_ns, stat.st_size))
    return found


class TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="analysis_catalog_"))
        self.registry = self.tmp / "stores"
        self.registry.mkdir()
        self.root = self.tmp / "artifact-root"
        self.root.mkdir()

    def tearDown(self) -> None:
        for path in self.tmp.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self) -> catalog_build.BuildResult:
        return build_catalog(self.registry, self.root)

    def versions(self) -> list[str]:
        return sorted(p.name for p in (self.root / "catalog" / "versions").iterdir())

    def current(self) -> str:
        return os.readlink(self.root / "catalog" / "current")


class SampleSizeScopeTest(TempDirCase):
    """The catalogue carries every Analysis's `sample_size_scope`, `variant_level` included
    (opengwasdb ADR 0117: a Dense or Hybrid release that keeps per-variant N)."""

    def test_every_analysis_has_its_scope_and_a_variant_level_one_keeps_its_sample_size(self) -> None:
        write_bundle(self.registry, "OGS-00001", layout="dense", rows=[
            analysis_row("A1"),
            analysis_row("A2", sample_size_scope="variant_level", sample_size="9000"),
        ])
        self.build()
        self.assertEqual(
            query(self.root, "SELECT analysis_id, sample_size_scope, sample_size FROM analyses ORDER BY id"),
            [("A1", "analysis_level", 1000), ("A2", "variant_level", 9000)],
        )
        self.assertEqual(
            query(self.root, "SELECT COUNT(*) FROM analyses WHERE sample_size_scope IS NULL"), [(0,)]
        )


    def test_the_built_release_decides_the_scope_not_the_manifest(self) -> None:
        # #618's 955: the generator emits `analysis_level` for every row, and the build
        # stores per-variant N, `variant_level`, where the source carries it.
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A2"), analysis_row("A3")])
        write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "sample_size_scope": "variant_level"},
            {"analysis_id": "A2", "sample_size_scope": "analysis_level"},
            {"analysis_id": "A3", "sample_size_scope": ""},
        ], columns=("sample_size_scope",))
        self.build()
        self.assertEqual(
            query(self.root, "SELECT analysis_id, sample_size_scope FROM analyses ORDER BY id"),
            [("A1", "variant_level"), ("A2", "analysis_level"), ("A3", None)],
        )

    def test_a_scope_the_engine_does_not_define_refuses_the_store(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        write_store_analyses(self.root, "OGS-00001", [{"analysis_id": "A1", "sample_size_scope": "per_cohort"}],
                             columns=("sample_size_scope",))
        self.build()
        self.assertEqual(query(self.root, "SELECT decision FROM selection"), [("refused",)])

    def test_another_physical_release_leaves_the_manifest_scope(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        path = write_store_analyses(self.root, "OGS-00001", [{"analysis_id": "A1", "sample_size_scope": "variant_level"}],
                                    columns=("sample_size_scope",))
        (path.parent / "manifest.json").write_text(json.dumps({"release_id": "OGS-00001-later"}), encoding="utf-8")
        self.build()
        self.assertEqual(query(self.root, "SELECT sample_size_scope FROM analyses"), [("analysis_level",)])


class BuiltAnalysisColumnsTest(TempDirCase):
    """The five 0.4.0 measurements come from each built Store's own analyses.tsv (#616)."""

    def test_a_store_with_all_five_columns_carries_their_typed_values(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A2")])
        write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "completion_observed_maf_floor": "0.0125",
             "completion_n_below_floor_total": "17", "observed_maf_floor": "0.025",
             "n_loci_5e8": "3", "n_unclumped_5e8": "4"},
            {"analysis_id": "A2", "completion_observed_maf_floor": "0.05",
             "completion_n_below_floor_total": "0", "observed_maf_floor": "0.1",
             "n_loci_5e8": "0", "n_unclumped_5e8": "2"},
        ])

        self.build()

        columns = ", ".join(BUILT_ANALYSIS_COLUMNS)
        self.assertEqual(
            query(self.root, f"SELECT {columns} FROM analyses ORDER BY analysis_id"),
            [(0.0125, 17, 0.025, 3, 4), (0.05, 0, 0.1, 0, 2)],
        )
        self.assertEqual(
            query(self.root, f"SELECT {', '.join(f'typeof({c})' for c in BUILT_ANALYSIS_COLUMNS)} "
                             "FROM analyses WHERE analysis_id = 'A1'"),
            [("real", "integer", "real", "integer", "integer")],
        )

    def test_an_observed_only_store_has_no_completion_floor_and_empty_cells_are_null(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "completion_observed_maf_floor": "",
             "completion_n_below_floor_total": "", "observed_maf_floor": "0.005",
             "n_loci_5e8": "7", "n_unclumped_5e8": "8"},
        ])

        self.build()

        self.assertEqual(
            query(self.root, "SELECT completion_observed_maf_floor, completion_n_below_floor_total, "
                             "observed_maf_floor, n_loci_5e8, n_unclumped_5e8 FROM analyses"),
            [(None, None, 0.005, 7, 8)],
        )

    def test_the_eaf_source_and_the_se_from_p_fraction_are_read_with_them(self) -> None:
        """Users need where an Analysis's frequencies came from and how much of its SE was derived from P
        (engine ADRs 0123, 0124; #643). The scan's counts stay in the Store."""
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A2"), analysis_row("A3")])
        write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "eaf_source": "reference_panel", "se_from_p_value": "0.4375",
             "effect_consistency_n_hits_z": "12"},
            {"analysis_id": "A2", "eaf_source": "study", "se_from_p_value": "0",
             "effect_consistency_n_hits_z": "3"},
            {"analysis_id": "A3", "eaf_source": "", "se_from_p_value": "", "effect_consistency_n_hits_z": ""},
        ], columns=("eaf_source", "se_from_p_value", "effect_consistency_n_hits_z"))

        self.build()

        self.assertEqual(
            query(self.root, "SELECT eaf_source, se_from_p_value, typeof(se_from_p_value) FROM analyses "
                             "ORDER BY analysis_id"),
            [("reference_panel", 0.4375, "real"), ("study", 0.0, "real"), (None, None, "null")],
        )
        columns = [r[1] for r in query(self.root, "PRAGMA table_info(analyses)")]
        self.assertNotIn("effect_consistency_n_hits_z", columns)

    def test_the_effect_labels_are_read_and_leave_no_analysis_out(self) -> None:
        """Users need what an effect means beside its scale, and every Analysis is listed whatever it
        is (ADR 0047). A blank is not known."""
        labels = ("effect_unit", "effect_type", "effect_exposure", "effect_exposure_unit", "effect_derivation")
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row("A1"), analysis_row("A2"), analysis_row("A3")])
        write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "effect_unit": "mmHg", "effect_type": "interaction",
             "effect_exposure": "current smoking", "effect_exposure_unit": "yes or no", "effect_derivation": ""},
            {"analysis_id": "A2", "effect_derivation": "mtag"},
            {"analysis_id": "A3"},
        ], columns=labels)

        self.build()

        self.assertEqual(
            query(self.root, f"SELECT listed, stored_effect_scale, {', '.join(labels)} FROM analyses ORDER BY analysis_id"),
            [(1, "sd", "mmHg", "interaction", "current smoking", "yes or no", None),
             (1, "sd", None, None, None, None, "mtag"), (1, "sd", None, None, None, None, None)],
        )
        # Not `continuous`: source units may be a yes/no trait analysed as 0/1.
        self.assertIsNone(catalog_policy.outcome_type("source_units", "total"))

    def test_a_store_built_before_them_leaves_them_null(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        write_store_analyses(self.root, "OGS-00001", [{"analysis_id": "A1", "observed_maf_floor": "0.01"}],
                             columns=("observed_maf_floor",))
        self.build()
        self.assertEqual(query(self.root, "SELECT eaf_source, se_from_p_value FROM analyses"), [(None, None)])

    def test_a_store_without_clump_count_columns_keeps_them_null(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        write_store_analyses(
            self.root,
            "OGS-00001",
            [{"analysis_id": "A1", "completion_observed_maf_floor": "0.02",
              "completion_n_below_floor_total": "9", "observed_maf_floor": ""}],
            columns=BUILT_ANALYSIS_COLUMNS[:3],
        )

        self.build()

        self.assertEqual(
            query(self.root, "SELECT completion_observed_maf_floor, completion_n_below_floor_total, "
                             "observed_maf_floor, n_loci_5e8, n_unclumped_5e8 FROM analyses"),
            [(0.02, 9, None, None, None)],
        )

    def test_each_admitted_stores_table_is_read_once_not_once_per_analysis(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A2")])
        write_bundle(self.registry, "OGS-00002", rows=[analysis_row("B1")])
        write_bundle(self.registry, "OGS-00003", status="candidate", validation=False)
        for store_id in ("OGS-00001", "OGS-00002", "OGS-00003"):
            write_store_analyses(self.root, store_id, [{"analysis_id": "unused", "n_loci_5e8": "1"}])
        real = catalog_policy._parse_store_analyses

        with mock.patch("analysis_catalog.policy._parse_store_analyses", wraps=real) as read:
            self.build()

        self.assertEqual(read.call_count, 2)
        self.assertEqual(
            sorted(call.args[1] for call in read.call_args_list), ["OGS-00001", "OGS-00002"],
        )

    def test_another_physical_releases_table_is_not_a_source_for_this_registered_release(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        path = write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "n_loci_5e8": "999"},
        ])
        (path.parent / "manifest.json").write_text(json.dumps({"release_id": "OGS-00001-later"}), encoding="utf-8")

        self.build()

        self.assertEqual(query(self.root, "SELECT n_loci_5e8 FROM analyses"), [(None,)])
        self.assertEqual(query(self.root, "SELECT decision FROM selection"), [("listed",)])

    def _record_releases(self, observed: str = "OGS-00001", **blocks: Any) -> None:
        path = self.registry / "OGS-00001" / "validation.yaml"
        record = yaml.safe_load(path.read_text(encoding="utf-8"))
        record["observed"]["release_id"] = observed
        record.update(blocks)
        path.write_text(yaml.safe_dump(record), encoding="utf-8")

    def _physical_release(self, release_id: str) -> None:
        path = write_store_analyses(self.root, "OGS-00001", [{"analysis_id": "A1", "n_loci_5e8": "4"}])
        (path.parent / "manifest.json").write_text(json.dumps({"release_id": release_id}), encoding="utf-8")

    def test_a_later_increments_release_is_the_one_its_record_observes(self) -> None:
        # Each publication states its release in `observed`; the history only follows it (#643).
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        self._record_releases(observed="OGS-00001-inc2", increments=[
            {"release_id": "OGS-00001-inc1", "published_at": "2026-11-01T00:00:00Z"},
            {"release_id": "OGS-00001-inc2", "published_at": "2026-12-01T00:00:00Z"},
        ])
        self._physical_release("OGS-00001-inc2")

        self.build()

        self.assertEqual(query(self.root, "SELECT n_loci_5e8 FROM analyses"), [(4,)])

    def test_the_latest_of_an_addition_and_an_increment_is_the_one_its_record_observes(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        self._record_releases(
            observed="OGS-00001-add1",
            increments=[{"release_id": "OGS-00001-inc1", "published_at": "2026-11-01T00:00:00Z"}],
            post_additions=[{"release_id": "OGS-00001-add1", "added_at": "2026-12-01T00:00:00Z"}],
        )
        self._physical_release("OGS-00001-add1")

        self.build()

        self.assertEqual(query(self.root, "SELECT n_loci_5e8 FROM analyses"), [(4,)])

    def test_a_correction_after_an_increment_keeps_its_physical_measurements(self) -> None:
        # A correction carries the Increment history forward and states its own release in `observed` (#643).
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        self._record_releases(observed="OGS-00001-c1",
                              increments=[{"release_id": "OGS-00001-i1", "published_at": "2026-11-01T00:00:00Z"}])
        self._physical_release("OGS-00001-c1")

        self.build()

        self.assertEqual(query(self.root, "SELECT release_id FROM stores"), [("OGS-00001-c1",)])
        self.assertEqual(query(self.root, "SELECT n_loci_5e8 FROM analyses"), [(4,)])

    def test_a_record_with_only_an_observed_release_still_matches_it(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        self._record_releases()
        self._physical_release("OGS-00001")

        self.build()

        self.assertEqual(query(self.root, "SELECT n_loci_5e8 FROM analyses"), [(4,)])

    def test_a_store_replaced_between_identity_and_table_reads_cannot_mix_releases(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        table = write_store_analyses(
            self.root, "OGS-00001", [{"analysis_id": "A1", "n_loci_5e8": "3"}],
            columns=("n_loci_5e8",),
        )
        store = table.parent
        replacement = self.tmp / "replacement"
        shutil.copytree(store, replacement)
        (replacement / "analyses.tsv").write_text("analysis_id\tn_loci_5e8\nA1\t9\n", encoding="utf-8")
        real_loads = catalog_policy.json.loads
        swapped = False

        def replace_after_identity(payload):
            nonlocal swapped
            if not swapped:
                store.rename(self.tmp / "replaced")
                replacement.rename(store)
                swapped = True
            return real_loads(payload)

        with mock.patch("analysis_catalog.policy.json.loads", side_effect=replace_after_identity):
            self.build()

        self.assertTrue(swapped)
        self.assertEqual(query(self.root, "SELECT n_loci_5e8 FROM analyses"), [(3,)])

    def test_source_tables_are_opened_once_across_versioning_and_parsing(self) -> None:
        from analysis_catalog import store_snapshot

        for store_id, analysis_id in (("OGS-00001", "A1"), ("OGS-00002", "B1")):
            write_bundle(self.registry, store_id, rows=[analysis_row(analysis_id)])
            write_store_analyses(
                self.root, store_id, [{"analysis_id": analysis_id, "n_loci_5e8": "3"}],
                columns=("n_loci_5e8",),
            )
        real = store_snapshot._read_at
        opened: list[str] = []

        def record_open(directory_fd: int, name: str) -> bytes | None:
            if name == "analyses.tsv":
                opened.append(name)
            return real(directory_fd, name)

        with mock.patch("analysis_catalog.store_snapshot._read_at", side_effect=record_open):
            self.build()

        self.assertEqual(len(opened), 2, "one analyses.tsv open per Store across the whole fresh build")

    def test_the_completion_count_is_defined_as_distinct_targets_not_observations(self) -> None:
        specification = " ".join(SPEC.read_text(encoding="utf-8").split())
        self.assertIn("distinct completion targets skipped below", specification)
        self.assertIn("excluding cells filled by crossover observations", specification)
        self.assertNotIn("its number of observations below that floor", specification)

    def test_a_malformed_built_store_value_refuses_the_whole_store(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1")])
        write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "n_loci_5e8": "not-a-count"},
        ])

        self.build()

        self.assertEqual(
            query(self.root, "SELECT decision, reason FROM selection"),
            [("refused", "Store analyses.tsv row 'A1': n_loci_5e8 'not-a-count' is not an integer")],
        )
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analyses"), [(0,)])


class InterruptedStoreReplacementTest(TempDirCase):
    """The real register transaction's store-set-aside gap is not absence (#616)."""

    store_id = "OGS-00001"

    def setUp(self) -> None:
        super().setUp()
        write_bundle(self.registry, self.store_id, rows=[analysis_row("A1")])
        table = write_store_analyses(
            self.root, self.store_id, [{"analysis_id": "A1", "n_loci_5e8": "3"}],
            columns=("n_loci_5e8",),
        )
        partial = paths.partial_store_path(self.store_id, root=self.root)
        shutil.copytree(table.parent, partial)
        (partial / "analyses.tsv").write_text("analysis_id\tn_loci_5e8\nA1\t9\n", encoding="utf-8")
        # The staged Store here is two files, not a Store an engine can verify, and these
        # tests are about what the catalogue reads, not the marker's identity (#627): the
        # branch's publication recovery refuses a marker with no verified identity.
        patcher = mock.patch.object(register.release_identity, "verify_staged")
        patcher.start()
        self.addCleanup(patcher.stop)

    def interrupt_at_store_set_aside(self) -> None:
        validation_path = self.registry / self.store_id / "validation.yaml"
        marker = register.build_publication_marker(
            store_id=self.store_id,
            archive=paths.replaced_dir(self.store_id, "20261221T230000Z", root=self.root),
            snapshot=None,
            replaced_store=register.ARCHIVE_REPLACED_STORE,
            validation_yaml=validation_path,
            previous_validation=validation_path.read_text(encoding="utf-8"),
            validation_record=yaml.safe_load(validation_path.read_text(encoding="utf-8")),
            register_record={"step": "register"},
            written_at="2026-12-21T23:00:00Z",
        )
        register.begin_publication(marker, self.root)

        def hold(name: str) -> None:
            if name == "store-set-aside":
                raise OSError("held at store-set-aside")

        with mock.patch.object(run, "fault_boundary", side_effect=hold):
            with self.assertRaisesRegex(OSError, "held at store-set-aside"):
                register.complete_publication(self.store_id, self.root)
        self.assertFalse(paths.store_path(self.store_id, root=self.root).exists())
        self.assertTrue(paths.backup_store_path(self.store_id, root=self.root).is_dir())
        self.assertTrue(paths.publication_marker(self.store_id, root=self.root).is_file())

    def assert_measurements_refused(self) -> None:
        result = self.build()
        decision = result.decisions[0]
        self.assertEqual(decision.decision, "refused")
        self.assertIn("live Store is missing", decision.reason)
        self.assertIn("after one retry", decision.reason)
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analyses"), [(0,)])

    def test_store_set_aside_before_build_is_an_explicit_refusal(self) -> None:
        self.interrupt_at_store_set_aside()
        self.assert_measurements_refused()

    def test_store_set_aside_after_manifest_read_is_an_explicit_refusal(self) -> None:
        from analysis_catalog import store_snapshot

        real = store_snapshot._read_at
        interrupted = False

        def interrupt_after_manifest(directory_fd: int, name: str) -> bytes | None:
            nonlocal interrupted
            payload = real(directory_fd, name)
            if name == "manifest.json" and not interrupted:
                interrupted = True
                self.interrupt_at_store_set_aside()
            return payload

        with mock.patch("analysis_catalog.store_snapshot._read_at", side_effect=interrupt_after_manifest):
            self.assert_measurements_refused()
        self.assertTrue(interrupted)


class ServingPolicyTest(unittest.TestCase):
    """One fixture bundle per serving-policy case, built once and only read."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="analysis_catalog_policy_"))
        registry, cls.root = cls.tmp / "stores", cls.tmp / "root"
        registry.mkdir()
        cls.root.mkdir()
        write_bundle(registry, "OGS-00001")
        write_bundle(registry, "OGS-00002", release={"access_posture": "controlled"})
        write_bundle(registry, "OGS-00003", release={"trial": True})
        write_bundle(registry, "OGS-00004", release={"access_posture": "embargoed"})
        write_bundle(registry, "OGS-00005", status="candidate", validation=False)
        write_bundle(registry, "OGS-00006", status="accepted", validation=False)
        write_bundle(registry, "OGS-00007", status="built")
        write_bundle(registry, "OGS-00008", status="superseded", release={"superseded_by": "OGS-00001"})
        write_bundle(registry, "OGS-00009", status="withdrawn")
        write_bundle(registry, "OGS-00010", n_analyses=7)
        write_bundle(registry, "OGS-00011", n_analyses="absent")
        write_bundle(registry, "OGS-00012", release={"trial": True, "access_posture": "embargoed"})
        write_bundle(registry, "OGS-00013", status="superseded", release={"trial": True, "superseded_by": "OGS-00001"})
        write_bundle(registry, "OGS-00014", status="withdrawn", release={"access_posture": "embargoed"})
        write_bundle(registry, "OGS-00015", rows=[analysis_row("A1", sample_size="lots")])
        write_bundle(registry, "OGS-00016")
        (registry / "OGS-00016" / "release.yaml").write_text("store_id: OGS-00016\n", encoding="utf-8")
        write_bundle(registry, "OGS-00017", release={"access_posture": None})
        write_bundle(registry, "OGS-00018", status="superseded", validation=False,
                     release={"superseded_by": "OGS-00001"})
        write_bundle(registry, "OGS-00019", status="withdrawn", validation=False)
        write_bundle(registry, "OGS-00020", status="withdrawn", validation_status="failed")
        write_bundle(registry, "OGS-00021", status="superseded", validation_status="passed_with_warnings",
                     release={"superseded_by": "OGS-00001"})
        write_bundle(registry, "OGS-00022", status="withdrawn", release={"superseded_by": "OGS-00001"})
        write_bundle(registry, "OGS-00023", observed_extra={"n_associations": -5})
        write_bundle(registry, "OGS-00024", observed_extra={"n_associations": 0})
        write_bundle(registry, "OGS-00025", status="superseded", n_analyses="absent",
                     release={"superseded_by": "OGS-00001"})
        write_bundle(registry, "OGS-00026", status="withdrawn", n_analyses="absent", validation_status="failed")
        (registry / "by-label").mkdir()
        build_catalog(registry, cls.root)
        cls.selection = {
            store: (decision, reason)
            for store, decision, reason in query(cls.root, "SELECT store_id, decision, reason FROM selection")
        }

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def decision(self, store_id: str) -> tuple[str, str]:
        return self.selection[store_id]

    def test_every_registered_store_release_has_one_decision(self) -> None:
        self.assertEqual(sorted(self.selection), [f"OGS-{n:05d}" for n in range(1, 27)])

    def test_a_validated_public_store_is_listed(self) -> None:
        self.assertEqual(
            self.decision("OGS-00001"),
            ("listed", "Release Status is validated, Access Posture is public"),
        )

    def test_a_controlled_store_is_listed_with_its_access_posture(self) -> None:
        self.assertEqual(
            self.decision("OGS-00002"),
            ("listed", "Release Status is validated, Access Posture is controlled"),
        )
        self.assertEqual(
            query(self.root, "SELECT store_id, access_posture FROM stores WHERE status = 'validated' ORDER BY store_id"),
            [("OGS-00001", "public"), ("OGS-00002", "controlled"), ("OGS-00024", "public")],
        )

    def test_a_trial_store_release_is_excluded(self) -> None:
        self.assertEqual(self.decision("OGS-00003"), ("excluded", "Trial Store Release"))

    def test_an_embargoed_store_is_excluded(self) -> None:
        self.assertEqual(self.decision("OGS-00004"), ("excluded", "Access Posture is embargoed"))

    def test_a_store_not_yet_validated_is_excluded(self) -> None:
        self.assertEqual(self.decision("OGS-00005"), ("excluded", "Release Status is candidate, not validated"))
        self.assertEqual(self.decision("OGS-00006"), ("excluded", "Release Status is accepted, not validated"))
        self.assertEqual(self.decision("OGS-00007"), ("excluded", "Release Status is built, not validated"))

    def test_a_superseded_or_withdrawn_store_is_a_placeholder(self) -> None:
        self.assertEqual(
            self.decision("OGS-00008"),
            ("placeholder", "Release Status is superseded: kept as placeholder rows, not listed"),
        )
        self.assertEqual(
            self.decision("OGS-00009"),
            ("placeholder", "Release Status is withdrawn: kept as placeholder rows, not listed"),
        )

    def test_a_retired_store_that_never_passed_validation_is_excluded_not_refused(self) -> None:
        for store_id in ("OGS-00018", "OGS-00019", "OGS-00020", "OGS-00026"):
            with self.subTest(store_id=store_id):
                self.assertEqual(self.decision(store_id), ("excluded", "retired before validation"))
        self.assertEqual(
            query(self.root, "SELECT COUNT(*) FROM analyses WHERE store_id IN "
                             "('OGS-00018', 'OGS-00019', 'OGS-00020', 'OGS-00026')"),
            [(0,)],
        )

    def test_a_retired_store_that_passed_validation_without_a_count_is_refused(self) -> None:
        self.assertEqual(
            self.decision("OGS-00025"),
            ("refused", "Validation Record has no integer observed.n_analyses"),
        )

    def test_a_retired_store_with_a_warned_validation_record_is_a_placeholder(self) -> None:
        self.assertEqual(
            self.decision("OGS-00021"),
            ("placeholder", "Release Status is superseded: kept as placeholder rows, not listed"),
        )

    def test_a_withdrawn_store_that_names_a_successor_fails_check(self) -> None:
        decision, reason = self.decision("OGS-00022")
        self.assertEqual(decision, "refused")
        self.assertTrue(reason.startswith("bundle.check() failed: "), reason)

    def test_a_negative_association_count_is_refused_and_zero_is_not(self) -> None:
        self.assertEqual(
            self.decision("OGS-00023"),
            ("refused", "Validation Record: n_associations -5 is not a non-negative integer"),
        )
        self.assertEqual(self.decision("OGS-00024")[0], "listed")

    def test_a_count_that_disagrees_with_the_validation_record_is_refused(self) -> None:
        self.assertEqual(
            self.decision("OGS-00010"),
            ("refused", "Release Manifest admits 2 Analyses but the Validation Record's observed.n_analyses is 7"),
        )

    def test_a_missing_validation_count_is_refused_not_matched(self) -> None:
        self.assertEqual(
            self.decision("OGS-00011"),
            ("refused", "Validation Record has no integer observed.n_analyses"),
        )

    def test_trial_and_embargo_come_before_any_other_rule(self) -> None:
        self.assertEqual(self.decision("OGS-00012"), ("excluded", "Trial Store Release"))
        self.assertEqual(self.decision("OGS-00013"), ("excluded", "Trial Store Release"))
        self.assertEqual(self.decision("OGS-00014"), ("excluded", "Access Posture is embargoed"))

    def test_a_non_numeric_value_in_a_numeric_column_refuses_the_store(self) -> None:
        self.assertEqual(
            self.decision("OGS-00015"),
            ("refused", "analyses.tsv row 'A1': sample_size 'lots' is not an integer"),
        )

    def test_a_bundle_that_fails_check_is_refused_with_the_errors(self) -> None:
        decision, reason = self.decision("OGS-00016")
        self.assertEqual(decision, "refused")
        self.assertTrue(reason.startswith("bundle.check() failed: "), reason)

    def test_a_listed_store_needs_an_access_posture(self) -> None:
        self.assertEqual(
            self.decision("OGS-00017"),
            ("refused", "Access Posture is None; a listed Store is public or controlled"),
        )

    def test_the_stores_table_holds_listed_and_placeholder_stores(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT store_id, label, status, layout, completion_state, n_analyses, "
                             "n_variants, n_associations, validated_at, opengwasdb_version "
                             "FROM stores ORDER BY store_id"),
            [
                ("OGS-00001", "label-OGS-00001", "validated", "dense", "observed_only", 2, 5000, None,
                 "2026-10-01T00:00:00Z", "0.3.0"),
                ("OGS-00002", "label-OGS-00002", "validated", "dense", "observed_only", 2, 5000, None,
                 "2026-10-01T00:00:00Z", "0.3.0"),
                ("OGS-00008", "label-OGS-00008", "superseded", "dense", "observed_only", 2, 5000, None,
                 "2026-10-01T00:00:00Z", "0.3.0"),
                ("OGS-00009", "label-OGS-00009", "withdrawn", "dense", "observed_only", 2, 5000, None,
                 "2026-10-01T00:00:00Z", "0.3.0"),
                ("OGS-00021", "label-OGS-00021", "superseded", "dense", "observed_only", 2, 5000, None,
                 "2026-10-01T00:00:00Z", "0.3.0"),
                ("OGS-00024", "label-OGS-00024", "validated", "dense", "observed_only", 2, 5000, 0,
                 "2026-10-01T00:00:00Z", "0.3.0"),
            ],
        )

    def test_reference_assembly_is_null_until_reported(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT DISTINCT reference_assembly FROM stores WHERE status = 'validated'"),
            [(None,)],
        )

    def test_catalog_meta_records_the_build(self) -> None:
        meta = dict(query(self.root, "SELECT key, value FROM catalog_meta"))
        self.assertEqual(sorted(meta), ["builder_version", "built_at", "registry_commit", "serving_policy",
                                        "silhouette_layout", "version"])
        self.assertEqual(meta["version"], os.path.basename(os.readlink(self.root / "catalog" / "current")))
        self.assertIsNone(meta["registry_commit"])
        self.assertEqual(json.loads(meta["serving_policy"]), list(POLICY))

    def test_the_recorded_policy_is_the_specs_table_and_the_adrs_list_verbatim(self) -> None:
        rows = [
            [cell.strip() for cell in line.strip("|\n").split("|")]
            for line in SPEC.read_text(encoding="utf-8").splitlines()
            if re.match(r"\| \d+ \|", line)
        ]
        self.assertEqual(
            [(int(row[0]), row[1], row[2].strip("`")) for row in rows],
            [(n, rule.fact, rule.decision) for n, rule in enumerate(RULES, start=1)],
        )
        self.assertEqual(list(POLICY), [f"{n}. {rule}" for n, rule in enumerate(RULES, start=1)])
        adr = " ".join(ADR.read_text(encoding="utf-8").split("**Serving policy.**")[1].split("**Schema")[0].split())
        position = 0
        for n, rule in enumerate(RULES, start=1):
            item = f"{n}. {rule.fact} — {rule.decision}"
            found = adr.find(item, position)
            self.assertGreaterEqual(found, 0, item)
            position = found + len(item)


class DeclaredAssociationCoverageTest(TempDirCase):
    """The catalog reads the coverage the Release Bundle declares (#341, ADR 0040).

    Not the Validation Record's `observed.association_coverage`: that is what
    opengwasdb's builder reported, which #298 makes the release's to declare.
    A Store whose record says something else, or nothing, is catalogued by its
    `release.yaml`.
    """

    def test_the_store_row_and_the_coverage_count_read_release_yaml(self) -> None:
        write_bundle(
            self.registry, "OGS-00001",
            release={"association_coverage": "signals_only"},
            observed_extra={"association_coverage": "cis_and_signals"},
            layout="ragged",
        )
        write_bundle(self.registry, "OGS-00002", release={"association_coverage": "cis"}, layout="ragged")
        self.build()
        self.assertEqual(
            query(self.root, "SELECT store_id, association_coverage FROM stores ORDER BY store_id"),
            [("OGS-00001", "signals_only"), ("OGS-00002", "cis")],
        )
        self.assertEqual(
            query(self.root, "SELECT value, n_analyses FROM counts WHERE dimension = 'coverage' "
                             "ORDER BY value"),
            [("cis", 2), ("signals_only", 2)],
        )


class StoreFactsTest(TempDirCase):
    """The catalog carries what Store Release Build observed about each Store (#502)."""

    def test_the_store_facts_reach_the_stores_table(self) -> None:
        write_bundle(
            self.registry, "OGS-00001",
            observed_extra={"store_bytes": 987654, "has_hm3": True, "has_rho": False,
                            "n_top_hits": {"5e-08": 4, "5e-06": 31}},
        )
        write_bundle(self.registry, "OGS-00002")
        self.build()
        self.assertEqual(
            query(self.root, "SELECT store_id, store_bytes, has_hm3, has_rho, n_top_hits FROM stores "
                             "ORDER BY store_id"),
            [("OGS-00001", 987654, 1, 0, '{"5e-06":31,"5e-08":4}'), ("OGS-00002", None, None, None, None)],
        )

    def test_each_store_row_names_the_release_its_record_served(self) -> None:
        """A pinned catalog version names each Store's release, so a reader can refuse another one (#627)."""
        write_bundle(self.registry, "OGS-00001", observed_extra={"release_id": "OGS-00001-r2"})
        # Recorded before #627: an Observed-Only release served its Store id.
        write_bundle(self.registry, "OGS-00002")
        self.build()
        self.assertEqual(
            query(self.root, "SELECT store_id, release_id FROM stores ORDER BY store_id"),
            [("OGS-00001", "OGS-00001-r2"), ("OGS-00002", "OGS-00002")],
        )

    def test_the_flag_columns_hold_only_0_1_or_null(self) -> None:
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute(DDL[0])
            for n, flag in enumerate((0, 1, None)):
                connection.execute(
                    "INSERT INTO stores (store_id, has_hm3, has_rho) VALUES (?, ?, ?)", (f"OGS-0000{n}", flag, flag)
                )
            for column in ("has_hm3", "has_rho"):
                with self.assertRaises(sqlite3.IntegrityError, msg=column):
                    connection.execute(f"INSERT INTO stores (store_id, {column}) VALUES ('OGS-00009', 2)")
        finally:
            connection.close()

    def test_the_completion_state_is_the_published_stores_not_the_declared_one(self) -> None:
        # A release that completes its own Store declares `reference_completed` from the start, but
        # until its completion is validated users query its Observed-Only Store (#307, ADR 0037).
        # The catalog read the declaration and listed OGS-00011 as completed while it was not (#611).
        completing = {"completion_state": "reference_completed",
                      "complete": {"command": "complete-dense", "options": {"ancestry": "EUR"}}}
        write_bundle(self.registry, "OGS-00001", build=completing,
                     observed_extra={"completion_state": "observed_only"})
        write_bundle(self.registry, "OGS-00002", build=completing,
                     observed_extra={"completion_state": "reference_completed"})
        write_bundle(self.registry, "OGS-00003")
        self.build()
        self.assertEqual(
            query(self.root, "SELECT store_id, completion_state FROM stores ORDER BY store_id"),
            [("OGS-00001", "observed_only"), ("OGS-00002", "reference_completed"), ("OGS-00003", "observed_only")],
        )

    def test_a_completion_state_that_contradicts_the_bundle_refuses_the_store(self) -> None:
        # An Observed-Only release cannot have published a completed Store, and no Store is "completed".
        write_bundle(self.registry, "OGS-00001", observed_extra={"completion_state": "reference_completed"})
        write_bundle(self.registry, "OGS-00002", observed_extra={"completion_state": "completed"})
        self.build()
        refusals = query(self.root, "SELECT store_id, decision, reason FROM selection ORDER BY store_id")
        self.assertEqual([(store_id, decision) for store_id, decision, _ in refusals],
                         [("OGS-00001", "refused"), ("OGS-00002", "refused")])
        for _, _, reason in refusals:
            with self.subTest(reason=reason):
                self.assertTrue(reason.startswith("Validation Record: "), reason)
                self.assertIn("observed.completion_state", reason)

    def test_a_flag_that_is_not_a_boolean_refuses_the_store(self) -> None:
        write_bundle(self.registry, "OGS-00001", observed_extra={"has_hm3": "yes"})
        self.build()
        self.assertEqual(
            query(self.root, "SELECT decision, reason FROM selection"),
            [("refused", "Validation Record: observed.has_hm3 'yes' is not true, false or null")],
        )


class AnalysesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="analysis_catalog_analyses_"))
        registry, cls.root = cls.tmp / "stores", cls.tmp / "root"
        registry.mkdir()
        cls.root.mkdir()
        write_bundle(registry, "OGS-00001", rows=[
            analysis_row("G1", source_label="Height", analysis_label="Standing height",
                         original_sd="0.5", n_cases="", sample_size="2500"),
            analysis_row("G2", source_label="Weight"),
            analysis_row("G3", exclude_from_build="true"),
            analysis_row("G4", sample_size_kind="case_control", n_cases="400", n_controls="600",
                         sample_size="1000"),
        ])
        write_bundle(registry, "OGS-00002", rows=[analysis_row("X1", tissue="liver", trait_bp="12345")])
        write_bundle(registry, "OGS-00003", status="candidate", validation=False)
        build_catalog(registry, cls.root)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_only_admitted_rows_of_listed_stores_are_analyses(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT id, store_id, analysis_id, status FROM analyses ORDER BY id"),
            [
                ("OGS-00001:G1", "OGS-00001", "G1", "validated"),
                ("OGS-00001:G2", "OGS-00001", "G2", "validated"),
                ("OGS-00001:G4", "OGS-00001", "G4", "validated"),
                ("OGS-00002:X1", "OGS-00002", "X1", "validated"),
            ],
        )

    def test_the_label_falls_back_to_the_source_label(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT id, analysis_label, source_label FROM analyses ORDER BY id LIMIT 3"),
            [
                ("OGS-00001:G1", "Standing height", "Height"),
                ("OGS-00001:G2", "Weight", "Weight"),
                ("OGS-00001:G4", None, None),
            ],
        )

    def test_a_missing_column_and_an_empty_cell_are_null(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT id, tissue, trait_bp, n_cases, original_sd FROM analyses ORDER BY id"),
            [
                ("OGS-00001:G1", None, None, None, 0.5),
                ("OGS-00001:G2", None, None, None, None),
                ("OGS-00001:G4", None, None, 400, None),
                ("OGS-00002:X1", "liver", 12345, None, None),
            ],
        )

    def test_numeric_columns_are_typed(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT typeof(sample_size), typeof(n_cases), typeof(n_controls), typeof(original_sd), "
                             "typeof(trait_bp) FROM analyses WHERE id = 'OGS-00001:G4'"),
            [("integer", "integer", "integer", "null", "null")],
        )
        self.assertEqual(
            query(self.root, "SELECT typeof(original_sd), typeof(trait_bp) FROM analyses WHERE id = 'OGS-00001:G1'"),
            [("real", "null")],
        )
        self.assertEqual(
            query(self.root, "SELECT typeof(trait_bp) FROM analyses WHERE id = 'OGS-00002:X1'"),
            [("integer",)],
        )


class StagedCatalogTest(unittest.TestCase):
    store_id = "OGS-00001"

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="staged_catalog_")))
        self.live_registry = self.tmp / "serving-checkout" / "stores"
        self.registry = self.tmp / "staged-checkout" / "stores"
        self.live_root = self.tmp / "serving-artifacts"
        self.stage_root = self.tmp / "staged-artifacts"
        self.stage_root.mkdir()
        self.write_release(self.live_registry, self.live_root, "0.3.0", "serving")
        self.write_release(self.registry, self.stage_root, "0.4.0", "staged")
        self.live = build_catalog(self.live_registry, self.live_root)
        self.live_before = self.serving_snapshot()

    def write_release(self, registry: Path, root: Path, format_version: str, analysis: str) -> None:
        write_bundle(
            registry, self.store_id, rows=[analysis_row(analysis)], observed_extra={"format_version": format_version},
        )
        manifest = paths.store_path(self.store_id, root=root) / "manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"format_version": format_version}))

    def serving_snapshot(self) -> dict[Path, str | bytes | None]:
        return {
            path: os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
            for root in (self.live_root, self.live_registry) for path in root.rglob("*")
        }

    def stage_catalog(self, *, root=None, registry=None, env=None):
        return subprocess.run(
            [sys.executable, "-m", "analysis_catalog", "--stage",
             "--artifact-root", str(root if root is not None else self.stage_root),
             "--registry", str(registry if registry is not None else self.registry)],
            env={
                **os.environ, "TMPDIR": str(self.tmp),
                "OPENGWASDB_SERVING_ARTIFACT_ROOT": str(self.live_root),
                "OPENGWASDB_SERVING_REGISTRY_ROOT": str(self.live_registry),
                **(env or {}),
            },
            capture_output=True, text=True,
        )

    def test_stage_refuses_aliases_before_writing_catalog(self) -> None:
        live_alias = self.tmp / "live-alias"
        live_alias.symlink_to(self.live_root, target_is_directory=True)
        registry_alias = self.registry.parent / "alias"
        registry_alias.symlink_to(self.live_registry, target_is_directory=True)
        local_catalog = self.stage_root / "catalog"
        for root, registry in (
            (live_alias, self.registry),
            (live_alias / "staging", self.registry),
            (self.stage_root, registry_alias),
            (self.stage_root, self.live_registry.parent / "stores" / self.store_id),
        ):
            with self.subTest(root=root, registry=registry):
                result = self.stage_catalog(root=root, registry=registry)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("stage isolation", result.stderr)
                self.assertFalse(local_catalog.exists())
        missing_guard = self.stage_catalog(env={"OPENGWASDB_SERVING_REGISTRY_ROOT": ""})
        self.assertNotEqual(missing_guard.returncode, 0)
        self.assertIn("stage isolation", missing_guard.stderr)
        local_catalog.symlink_to(self.live_root / "catalog", target_is_directory=True)
        for path in ("catalog", "versions", "current"):
            with self.subTest(path=path):
                result = self.stage_catalog()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("stage isolation", result.stderr)
                self.assertEqual(self.serving_snapshot(), self.live_before)
                if path == "catalog":
                    local_catalog.unlink()
                    local_catalog.mkdir()
                    (local_catalog / "versions").symlink_to(self.live.path.parent, target_is_directory=True)
                elif path == "versions":
                    (local_catalog / "versions").unlink()
                    (local_catalog / "versions").mkdir()
                    (local_catalog / "current").symlink_to(self.live.path, target_is_directory=True)

    def test_retry_after_interruption_and_rehearse_paired_activation_and_rollback(self) -> None:
        # Kill the catalog CLI at the render seam, after it has written its partial version.
        quarto = self.tmp / "interrupt-render" / "bin" / "quarto"
        quarto.parent.mkdir(parents=True)
        quarto.write_text('#!/bin/sh\nkill -KILL "$PPID"\n')
        quarto.chmod(0o755)
        interrupted = self.stage_catalog(env={"CONDA_PREFIX": str(quarto.parent.parent)})
        self.assertEqual(interrupted.returncode, -9, interrupted.stdout + interrupted.stderr)
        catalog = self.stage_root / "catalog"
        pointer = catalog / "current"
        self.assertFalse(pointer.is_symlink())
        partial, = (catalog / "versions").glob("*.partial")
        self.assertTrue((partial / "catalog.sqlite").is_file())
        self.assertEqual(self.serving_snapshot(), self.live_before)

        retry = self.stage_catalog(env={"XDG_CACHE_HOME": str(self.live_root)})
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("published:", retry.stdout)
        self.assertFalse(partial.exists())
        version = pointer.resolve(strict=True)
        self.assertEqual(version.parent, catalog / "versions")
        self.assertNotEqual(version.name, self.live.version)
        self.assertTrue((version / "summary.html").is_file())
        self.assertEqual(query(self.stage_root, "SELECT id FROM listed_analyses"), [(f"{self.store_id}:staged",)])
        self.assertEqual(self.serving_snapshot(), self.live_before)
        no_op = self.stage_catalog()
        self.assertEqual(no_op.returncode, 0, no_op.stdout + no_op.stderr)
        self.assertIn("unchanged: no-op", no_op.stdout)

        # The fixture activation binds the Catalog Root and Store Root together,
        # as one deployment config for the API and its workers.
        active = self.tmp / "active-deployment.json"

        def activate(root: Path, deployment: str) -> None:
            next_config = active.with_suffix(".tmp")
            next_config.write_text(json.dumps({
                "OGDB_CATALOG_ROOT": str(root / "catalog"), "OGDB_STORE_ROOT": str(root),
                "api": deployment, "workers": deployment,
            }))
            os.replace(next_config, active)

        def verify(deployment: str, format_version: str, analysis: str) -> None:
            config = json.loads(active.read_text())
            self.assertEqual((config["api"], config["workers"]), (deployment, deployment))
            catalog_root = Path(config["OGDB_CATALOG_ROOT"])
            resolved = (catalog_root / "current").resolve(strict=True)
            self.assertEqual(resolved.parent, catalog_root / "versions")
            with sqlite3.connect(f"file:{resolved / 'catalog.sqlite'}?mode=ro", uri=True) as connection:
                self.assertEqual(
                    connection.execute("SELECT store_id, format_version FROM stores").fetchall(),
                    [(self.store_id, format_version)],
                )
                self.assertEqual(
                    connection.execute("SELECT id FROM listed_analyses").fetchall(),
                    [(f"{self.store_id}:{analysis}",)],
                )
            manifest = paths.store_path(self.store_id, root=config["OGDB_STORE_ROOT"]) / "manifest.json"
            self.assertEqual(json.loads(manifest.read_text())["format_version"], format_version)

        activate(self.live_root, "api-workers-0.3.0")
        verify("api-workers-0.3.0", "0.3.0", "serving")
        previous = active.read_bytes()
        activate(self.stage_root, "api-workers-0.4.0")
        verify("api-workers-0.4.0", "0.4.0", "staged")
        activate(self.live_root, "api-workers-0.3.0")
        verify("api-workers-0.3.0", "0.3.0", "serving")
        self.assertEqual(active.read_bytes(), previous)
        self.assertEqual(pointer.resolve(strict=True), version)
        self.assertEqual(self.serving_snapshot(), self.live_before)

    def test_stage_refuses_an_aliased_cached_version_before_moving_current(self) -> None:
        staged = build_catalog(self.registry, self.stage_root)
        versions = staged.path.parent
        current = versions.parent / "current"
        moved_version = versions.parent / "archive" / staged.version
        moved_version.parent.mkdir()
        staged.path.rename(moved_version)
        staged.path.symlink_to(moved_version, target_is_directory=True)
        shutil.copytree(self.live.path, versions / "previous")
        current.unlink()
        current.symlink_to("versions/previous")
        before = snapshot(self.stage_root)

        result = self.stage_catalog()

        self.assertEqual(os.readlink(current), "versions/previous", result.stdout + result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage isolation", result.stderr)
        self.assertIn(str(staged.path), result.stderr)
        self.assertEqual(snapshot(self.stage_root), before)
        self.assertEqual(self.serving_snapshot(), self.live_before)

    def test_staged_summary_keeps_scratch_and_child_temp_and_cache_under_partial_version(self) -> None:
        quarto = self.tmp / "record-render" / "bin" / "quarto"
        quarto.parent.mkdir(parents=True)
        quarto.write_text(
            '#!/bin/sh\n'
            'set -eu\n'
            'mkdir -p "$XDG_CACHE_HOME/quarto/sass"\n'
            'touch "$XDG_CACHE_HOME/quarto/sass/sass.kv"\n'
            'printf "%s\\n" "$PWD" "$TMPDIR" "$TMP" "$TEMP" "$XDG_CACHE_HOME" > summary.html\n'
        )
        quarto.chmod(0o755)
        result = self.stage_catalog(env={
            "CONDA_PREFIX": str(quarto.parent.parent),
            **dict.fromkeys(("TMPDIR", "TMP", "TEMP", "XDG_CACHE_HOME"), str(self.live_root)),
        })

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        version = (self.stage_root / "catalog" / "current").resolve(strict=True)
        partial = version.with_name(f"{version.name}.partial")
        cwd, tmpdir, tmp, temp, cache = (version / "summary.html").read_text().splitlines()
        self.assertEqual(Path(cwd).parent, partial)
        self.assertEqual([tmpdir, tmp, temp], [cwd, cwd, cwd])
        self.assertEqual(cache, cwd)
        self.assertFalse((version / Path(cwd).name).exists())
        self.assertFalse(partial.exists())
        self.assertEqual(self.serving_snapshot(), self.live_before)

    def test_staged_build_owner_refuses_the_serving_root(self) -> None:
        with mock.patch.dict(os.environ, {
            "OPENGWASDB_SERVING_ARTIFACT_ROOT": str(self.live_root),
            "OPENGWASDB_SERVING_REGISTRY_ROOT": str(self.live_registry),
        }):
            with self.assertRaisesRegex(paths.StageIsolationError, "overlaps"):
                build_catalog(self.registry, self.live_root, staged=True)
        self.assertEqual(self.serving_snapshot(), self.live_before)

    def test_a_serving_silhouettes_file_linked_to_a_staged_one_is_refused(self) -> None:
        serving = silhouettes.path_of(self.live_root, self.store_id)
        serving.parent.mkdir(parents=True)
        staged = silhouettes.path_of(self.stage_root, self.store_id)
        serving.symlink_to(staged)
        with mock.patch.dict(os.environ, {
            "OPENGWASDB_SERVING_ARTIFACT_ROOT": str(self.live_root),
            "OPENGWASDB_SERVING_REGISTRY_ROOT": str(self.live_registry),
        }):
            with self.assertRaisesRegex(paths.StageIsolationError, "overlaps serving path"):
                paths.require_no_serving_aliases([staged.parent])

    def test_stage_refuses_serving_records_aliased_to_catalog_versions(self) -> None:
        serving_records = paths.records_dir(self.store_id, root=self.live_root)
        staged_catalog = self.stage_root / "catalog"
        serving_records.symlink_to(staged_catalog / "versions", target_is_directory=True)
        before = self.serving_snapshot()

        result = self.stage_catalog()

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("stage isolation", result.stderr)
        self.assertIn(str(serving_records), result.stderr)
        self.assertFalse(staged_catalog.exists())
        self.assertEqual(self.serving_snapshot(), before)

    def test_stage_refuses_a_hard_link_to_a_serving_catalog_file(self) -> None:
        directory = self.stage_root / "catalog" / "versions" / "interrupted.partial"
        directory.mkdir(parents=True)
        linked_database = directory / "catalog.sqlite"
        linked_database.hardlink_to(self.live.path / "catalog.sqlite")
        before = snapshot(self.stage_root)

        result = self.stage_catalog()

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("hard link", result.stderr)
        self.assertIn(str(linked_database), result.stderr)
        self.assertEqual(snapshot(self.stage_root), before)
        self.assertEqual(self.serving_snapshot(), self.live_before)


class VersionsTest(TempDirCase):
    def edit_label(self, label: str) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1", source_label=label), analysis_row("A2")])

    def test_an_unchanged_rebuild_writes_nothing(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        first = self.build()
        before = snapshot(self.root)
        second = self.build()
        self.assertEqual(second.version, first.version)
        self.assertFalse(second.published)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(self.versions(), [first.version])
        self.assertEqual(self.current(), f"versions/{first.version}")

    def test_an_edited_manifest_row_gives_a_new_version_and_the_report_names_it(self) -> None:
        self.edit_label("Height")
        first = self.build()
        self.edit_label("Standing height")
        second = self.build()
        self.assertNotEqual(second.version, first.version)
        self.assertTrue(second.published)
        self.assertEqual(self.versions(), sorted([first.version, second.version]))
        self.assertEqual(self.current(), f"versions/{second.version}")
        self.assertEqual(
            query(self.root, "SELECT source_label FROM analyses WHERE id = 'OGS-00001:A1'"),
            [("Standing height",)],
        )
        report = (self.root / "catalog" / "current" / "report.md").read_text(encoding="utf-8")
        self.assertIn("Analyses added: 0", report)
        self.assertIn("Analyses removed: 0", report)
        self.assertIn("Analyses with changed metadata: 1", report)
        self.assertIn("- OGS-00001:A1 (analysis_label, source_label)", report)

    def test_the_previous_version_stays_readable(self) -> None:
        self.edit_label("Height")
        first = self.build()
        self.edit_label("Standing height")
        self.build()
        connection = sqlite3.connect(self.root / "catalog" / "versions" / first.version / "catalog.sqlite")
        try:
            self.assertEqual(
                connection.execute("SELECT source_label FROM analyses WHERE id = 'OGS-00001:A1'").fetchall(),
                [("Height",)],
            )
        finally:
            connection.close()

    def test_every_change_is_in_changes_tsv_beyond_the_reports_sample(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row(f"A{n:04d}") for n in range(250)])
        self.build()
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row(f"A{n:04d}", source_label="edited") for n in range(250)
        ] + [analysis_row("Z1")])
        self.build()
        version = self.root / "catalog" / "current"
        with open(version / "changes.tsv", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle, delimiter="\t"))
        self.assertEqual(rows[0], ["id", "change"])
        self.assertEqual(len(rows), 252)
        self.assertEqual(rows[1], ["OGS-00001:A0000", "changed"])
        self.assertEqual(rows[-1], ["OGS-00001:Z1", "added"])
        report = (version / "report.md").read_text(encoding="utf-8")
        self.assertIn("Analyses with changed metadata: 250", report)
        self.assertIn("changes.tsv", report)
        self.assertLess(report.count("- OGS-00001:A"), 250)

    def test_an_added_and_a_removed_analysis_are_reported(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A2")])
        self.build()
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A2"), analysis_row("A3")])
        self.build()
        report = (self.root / "catalog" / "current" / "report.md").read_text(encoding="utf-8")
        self.assertIn("Analyses added: 1\n", report)
        self.assertIn("- OGS-00001:A3\n", report)
        self.assertIn("Analyses removed: 1\n", report)
        self.assertIn("- OGS-00001:A1\n", report)

    def test_editing_an_excluded_stores_manifest_gives_a_new_version(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        write_bundle(self.registry, "OGS-00002", status="candidate", validation=False)
        first = self.build()
        write_bundle(self.registry, "OGS-00002", status="candidate", validation=False,
                     rows=[analysis_row("B1")])
        self.assertNotEqual(self.build().version, first.version)

    def test_a_change_to_an_excluded_stores_decision_gives_a_new_version(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        write_bundle(self.registry, "OGS-00002", status="candidate", validation=False)
        first = self.build()
        write_bundle(self.registry, "OGS-00002", status="accepted", validation=False)
        second = self.build()
        self.assertNotEqual(second.version, first.version)
        self.assertEqual(
            query(self.root, "SELECT reason FROM selection WHERE store_id = 'OGS-00002'"),
            [("Release Status is accepted, not validated",)],
        )

    def test_a_rebuild_repoints_current_without_writing_a_version(self) -> None:
        self.edit_label("Height")
        first = self.build()
        self.edit_label("Standing height")
        second = self.build()
        catalog = self.root / "catalog"
        (catalog / "current").unlink()
        (catalog / "current").symlink_to(f"versions/{first.version}")
        self.edit_label("Standing height")
        rebuilt = self.build()
        self.assertEqual(rebuilt.version, second.version)
        self.assertFalse(rebuilt.published)
        self.assertEqual(self.current(), f"versions/{second.version}")
        self.assertEqual(self.versions(), sorted([first.version, second.version]))

    def test_an_unreadable_cached_version_leaves_current_in_place(self) -> None:
        self.edit_label("Height")
        previous = self.build()
        self.edit_label("Standing height")
        cached = self.build()
        database_path = cached.path / "catalog.sqlite"
        database_bytes = database_path.read_bytes()
        current = self.root / "catalog" / "current"
        previous_target = f"versions/{previous.version}"
        for damage in ("missing database", "invalid database", "missing selection table"):
            with self.subTest(damage=damage):
                current.unlink()
                current.symlink_to(previous_target)
                database_path.write_bytes(database_bytes)
                if damage == "missing database":
                    database_path.unlink()
                elif damage == "invalid database":
                    database_path.write_bytes(b"invalid SQLite contents")
                else:
                    with sqlite3.connect(database_path) as connection:
                        connection.execute("DROP TABLE selection")
                before = snapshot(self.root)

                with self.assertRaisesRegex(CatalogError, re.escape(str(database_path))):
                    try:
                        self.build()
                    finally:
                        self.assertEqual(self.current(), previous_target)
                self.assertEqual(snapshot(self.root), before)
                self.assertEqual(
                    query(self.root, "SELECT source_label FROM analyses WHERE id = 'OGS-00001:A1'"),
                    [("Height",)],
                )

    def test_a_sixth_version_prunes_the_oldest(self) -> None:
        built = []
        for n in range(6):
            self.edit_label(f"Label {n}")
            built.append(self.build().version)
        self.assertEqual(self.versions(), sorted(built[1:]))
        self.assertEqual(self.current(), f"versions/{built[5]}")

    def test_pruning_never_deletes_the_version_current_names(self) -> None:
        built = []
        for n in range(3):
            self.edit_label(f"Label {n}")
            built.append(self.build().version)
        (self.root / "catalog" / "current").unlink()
        (self.root / "catalog" / "current").symlink_to(f"versions/{built[0]}")
        catalog_publish.prune(self.root, keep=1)
        self.assertEqual(self.versions(), sorted([built[0], built[2]]))

    def test_a_stale_partial_directory_is_replaced(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        probe = self.build()
        shutil.rmtree(self.root / "catalog")
        stale = self.root / "catalog" / "versions" / f"{probe.version}.partial"
        stale.mkdir(parents=True)
        (stale / "junk").write_text("left by a crashed build")
        self.build()
        self.assertEqual(self.versions(), [probe.version])


class ForwardPromotionTest(TempDirCase):
    """Catalogue promotion is serialised and only moves forward, so a concurrent release is never dropped (#619)."""

    def git(self, *args: str, cwd: Path | None = None) -> str:
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@invalid", *args],
                              cwd=cwd or self.tmp, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def setUp(self) -> None:
        super().setUp()
        self.git("init", "-q")
        write_bundle(self.registry, "OGS-00001")
        self.git("add", "-A")
        self.git("commit", "-qm", "one")
        self.first = self.git("rev-parse", "HEAD")

    def test_a_build_from_a_checkout_without_a_landed_release_is_not_promoted(self) -> None:
        old = self.tmp / "old"
        self.git("worktree", "add", "-q", "--detach", str(old), self.first)
        write_bundle(self.registry, "OGS-00002")
        self.git("add", "-A")
        self.git("commit", "-qm", "another Store's release lands")
        landed = build_catalog(self.registry, self.root)
        write_bundle(old / "stores", "OGS-00001", rows=[analysis_row("A1", source_label="edited"), analysis_row("A2")])
        self.git("add", "-A", cwd=old)
        self.git("commit", "-qm", "an older checkout's change", cwd=old)
        with self.assertRaisesRegex(CatalogError, "does not contain: promoting would drop what that commit published"):
            build_catalog(old / "stores", self.root)
        self.assertEqual(self.current(), f"versions/{landed.version}")
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1", source_label="edited"), analysis_row("A2")])
        self.git("add", "-A")
        self.git("commit", "-qm", "the change, on top of the landed release")
        forward = build_catalog(self.registry, self.root)
        self.assertTrue(forward.repointed)
        self.assertEqual(sorted(r[0] for r in query(self.root, "SELECT DISTINCT store_id FROM analyses")),
                         ["OGS-00001", "OGS-00002"])

    def test_a_concurrent_build_waits_for_the_promotion_lock(self) -> None:
        import threading
        import time
        from analysis_catalog import publish
        released = threading.Event()

        def hold() -> None:
            with publish.promotion_lock(self.root):
                time.sleep(0.6)
            released.set()

        holder = threading.Thread(target=hold)
        holder.start()
        time.sleep(0.1)
        build_catalog(self.registry, self.root)
        self.assertTrue(released.is_set(), "the build ran while another held the promotion lock")
        holder.join()


class ScaleTest(TempDirCase):
    """The version is known before any per-row work, and rows stream in one Store at a time (#323, #324)."""

    def test_a_rebuild_whose_version_exists_reads_no_bundle_and_no_manifest_row(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        write_bundle(self.registry, "OGS-00002", status="candidate", validation=False)
        write_bundle(self.registry, "OGS-00003", rows=[analysis_row("A1", sample_size="lots")])
        first = self.build()
        with mock.patch.object(catalog_build, "decide", side_effect=AssertionError("decided")), \
                mock.patch("opengwasdb.model.analyses.read_analyses", side_effect=AssertionError("read")), \
                mock.patch("analysis_catalog.policy._parse_store_analyses", side_effect=AssertionError("Store parsed")), \
                mock.patch("ogstores.bundle.load", side_effect=AssertionError("loaded")):
            again = self.build()
        self.assertFalse(again.published)
        self.assertEqual(again.version, first.version)
        self.assertEqual(
            [(d.store_id, d.decision, d.reason) for d in again.decisions],
            [(d.store_id, d.decision, d.reason) for d in first.decisions],
        )

    def test_a_store_refused_on_its_last_row_leaves_no_row_and_the_others_stay(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A2", sample_size="lots")])
        write_bundle(self.registry, "OGS-00002")
        write_bundle(self.registry, "OGS-00003", rows=[analysis_row("C1")])
        result = self.build()
        self.assertEqual([d.decision for d in result.decisions], ["refused", "listed", "listed"])
        self.assertEqual(
            query(self.root, "SELECT store_id, COUNT(*) FROM analyses GROUP BY store_id"),
            [("OGS-00002", 2), ("OGS-00003", 1)],
        )
        self.assertEqual(query(self.root, "SELECT store_id FROM stores ORDER BY store_id"),
                         [("OGS-00002",), ("OGS-00003",)])
        self.assertEqual(query(self.root, "SELECT n_analyses FROM counts WHERE dimension = 'store' ORDER BY value"),
                         [(2,), (1,)])

    def test_stores_are_decided_one_at_a_time_as_their_rows_are_written(self) -> None:
        for n in (1, 2, 3):
            write_bundle(self.registry, f"OGS-0000{n}")
        consumed: list[int] = []
        seen_at_decision: list[list[int]] = []
        real = catalog_build.decide

        def spy(bundle, registry, snapshot, *tables):
            seen_at_decision.append(list(consumed))
            decision = real(bundle, registry, snapshot, *tables)
            rows = decision.analyses
            consumed.append(0)

            def counted():
                for row in rows:
                    consumed[-1] += 1
                    yield row
            return type(decision)(decision.store_id, decision.decision, decision.reason, decision.store, counted())

        with mock.patch.object(catalog_build, "decide", spy):
            self.build()
        # Each Store's rows were all written before the next Store was decided.
        self.assertEqual(seen_at_decision, [[], [2], [2, 2]])


class VersionInputsTest(TempDirCase):
    """The version covers everything a decision depends on, and the publication is durable (#323)."""

    def setUp(self) -> None:
        super().setUp()
        write_bundle(self.registry, "OGS-00001")

    def test_a_change_to_the_ogstores_source_gives_a_new_version(self) -> None:
        copy = self.tmp / "ogstores"
        shutil.copytree(Path(catalog_publish.OGSTORES_DIR), copy, ignore=shutil.ignore_patterns("__pycache__"))
        with mock.patch.object(catalog_publish, "OGSTORES_DIR", copy):
            first = self.build()
            self.assertFalse(self.build().published)
            with open(copy / "bundle.py", "a", encoding="utf-8") as handle:
                handle.write("\n# a change to check()\n")
            second = self.build()
        self.assertNotEqual(second.version, first.version)
        self.assertTrue(second.published)

    def test_a_different_opengwasdb_install_gives_a_new_version(self) -> None:
        first = self.build()
        with mock.patch.object(catalog_publish, "opengwasdb_identity", return_value="opengwasdb 9.9.9"):
            second = self.build()
        self.assertNotEqual(second.version, first.version)

    def test_the_opengwasdb_identity_names_its_version_and_commit(self) -> None:
        identity = catalog_publish.opengwasdb_identity()
        self.assertRegex(identity, r"^opengwasdb \S+")
        self.assertRegex(identity, r"commit [0-9a-f]{40}")

    def test_a_registered_directory_without_files_changes_the_version(self) -> None:
        first = self.build()
        (self.registry / "OGS-00002").mkdir()
        second = self.build()
        self.assertNotEqual(second.version, first.version)
        self.assertEqual([d.store_id for d in second.decisions], ["OGS-00001", "OGS-00002"])
        self.assertEqual(second.decisions[1].decision, "refused")
        (self.registry / "OGS-00002").rmdir()
        self.assertEqual(self.build().version, first.version)

    def test_the_version_does_not_depend_on_the_hashing_chunk_size(self) -> None:
        first = self.build()
        with mock.patch.object(catalog_publish, "CHUNK_SIZE", 7):
            self.assertEqual(
                catalog_publish.compute_version(
                    self.registry, ["OGS-00001"],
                    store_snapshots=catalog_build.read_store_snapshots(["OGS-00001"], self.root),
                ),
                first.version,
            )

    def test_a_built_stores_analysis_measurements_are_version_inputs(self) -> None:
        path = write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "n_loci_5e8": "3"},
            {"analysis_id": "A2", "n_loci_5e8": "4"},
        ], columns=("n_loci_5e8",))
        first = self.build()
        path.write_text(path.read_text(encoding="utf-8").replace("A1\t3", "A1\t5"), encoding="utf-8")
        second = self.build()
        self.assertNotEqual(second.version, first.version)
        self.assertEqual(
            query(self.root, "SELECT n_loci_5e8 FROM analyses WHERE analysis_id = 'A1'"), [(5,)]
        )

    def test_a_published_version_is_fsynced_before_the_rename_and_its_parents_after(self) -> None:
        real = os.fsync
        synced: list[str] = []

        def spy(fd: int) -> None:
            synced.append(os.readlink(f"/proc/self/fd/{fd}"))
            real(fd)

        with mock.patch("os.fsync", spy):
            result = self.build()
        partial_dir = f"{result.version}.partial"
        before = [Path(p) for p in synced if partial_dir in p]
        # Every file of the version, and the directory itself, while it is still `.partial`.
        self.assertEqual(
            sorted(p.name for p in before if p.name != partial_dir),
            sorted(p.name for p in result.path.iterdir()),
        )
        self.assertIn(partial_dir, [p.name for p in before])
        # Then `versions/` after the rename, and `catalog/` after the `current` swap.
        self.assertEqual(
            [Path(p) for p in synced if partial_dir not in p],
            [self.root / "catalog" / "versions", self.root / "catalog"],
        )


class LicenceTest(TempDirCase):
    """Each row's licence and commercial use, from the licence table where the cell is the old blanket text (#647)."""

    BLANKET = "EBI GWAS Catalog terms of use"

    def write_tables(self, rows: str) -> Path:
        folder = licences.directory(self.tmp)
        folder.mkdir(parents=True)
        shutil.copyfile(licences.directory(paths.REPO_ROOT) / licences.TERMS_FILE, folder / licences.TERMS_FILE)
        (folder / licences.COLLECTIONS_FILE).write_text(
            f"source_collection_id\tblanket_license\tnote\ngwas-catalog-ssf\t{self.BLANKET}\tfixture\n", encoding="utf-8")
        table = folder / "gwas-catalog-ssf.tsv"
        table.write_text("\t".join(licences.STUDY_COLUMNS) + "\n" + rows, encoding="utf-8")
        return table

    def setUp(self) -> None:
        super().setUp()
        self.table = self.write_tables(
            "GCST1\tCC0-1.0\t\tfixture\t2026-12-27\tyes\tyes\t\t\n"
            "GCST2\tCORECT-academic\t\tfixture\t2026-12-27\tno\tyes\t\t\n"
            "GCST3\tEMBL-EBI-Terms-of-Use\t\tfixture\t2026-12-27\tunclear\tunclear\t\t\n")
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row("GCST1", source_analysis_id="GCST1", license=self.BLANKET),
            # A row generation wrote from the table, under another registry id.
            analysis_row("ns-GCST2", source_analysis_id="GCST2", license="CORECT-academic"),
            analysis_row("GCST3", source_analysis_id="GCST3", license="Bespoke terms"),
            analysis_row("ukb-b-1", license="UK Biobank terms of access"),
            analysis_row("GCST9", source_analysis_id="GCST9", license=self.BLANKET),
        ])

    def test_each_row_shows_its_licence_its_commercial_use_and_where_they_came_from(self) -> None:
        self.build()
        self.assertEqual(
            query(self.root, "SELECT analysis_id, license, license_commercial_use, license_source "
                             "FROM listed_analyses ORDER BY analysis_id"),
            [
                ("GCST1", "CC0-1.0", "yes", "licence_table"),
                ("GCST3", "Bespoke terms", None, "analyses.tsv"),
                ("GCST9", self.BLANKET, None, "analyses.tsv"),
                ("ns-GCST2", "CORECT-academic", "no", "analyses.tsv"),
                ("ukb-b-1", "UK Biobank terms of access", None, "analyses.tsv"),
            ],
        )

    def test_a_change_to_a_licence_table_gives_a_new_version(self) -> None:
        first = self.build()
        self.table.write_text(self.table.read_text(encoding="utf-8").replace(
            "GCST1\tCC0-1.0\t\tfixture\t2026-12-27\tyes\tyes", "GCST1\tnot-listed\t\tfixture\t2026-12-27\tunclear\tunclear"),
            encoding="utf-8")
        second = self.build()
        self.assertNotEqual(second.version, first.version)
        self.assertEqual(query(self.root, "SELECT license, license_commercial_use FROM analyses WHERE analysis_id = 'GCST1'"),
                         [("not-listed", "unclear")])

    def test_an_unreadable_licence_table_refuses_the_build(self) -> None:
        self.table.write_text(self.table.read_text(encoding="utf-8").replace("\tyes\tyes", "\tmaybe\tyes"),
                              encoding="utf-8")
        with self.assertRaisesRegex(CatalogError, "commercial_use is 'maybe'"):
            self.build()


class DescriptionTest(TempDirCase):
    """Reviewed labels and ancestry mixtures, shown before a Store carries them (#696, #698)."""

    def setUp(self) -> None:
        super().setUp()
        self.folder = descriptions.directory(self.tmp)
        self.folder.mkdir(parents=True)
        self.write(descriptions.LABELS_FILE, descriptions.LABELS_COLUMNS,
                   ["OGS-00001", "A1", "Waist", "Waist (females)", "fixture", "2026-12-29"])
        self.write(descriptions.ANCESTRY_FILE, descriptions.ANCESTRY_COLUMNS,
                   ["OGS-00001", "A2", "EUR", "East Asian; European", "0.75", "fixture", "2026-12-29"],
                   ["OGS-00001", "A3", "EUR", "Other", "", "fixture", "2026-12-29"])

    def write(self, name: str, columns: tuple[str, ...], *rows: list[str]) -> None:
        (self.folder / name).write_text("".join("\t".join(r) + "\n" for r in [list(columns), *rows]), encoding="utf-8")

    def bundle(self, label: str = "Waist", **a2: str) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row("A1", analysis_label=label, source_label="Waist"),
            analysis_row("A2", analysis_label="Waist", **a2),
            analysis_row("A3"),
        ])

    def test_each_row_shows_its_reviewed_label_and_mixture_and_where_the_label_came_from(self) -> None:
        self.bundle()
        # Another Store's Analysis of the same id is not described.
        write_bundle(self.registry, "OGS-00002", rows=[analysis_row("A1", analysis_label="Waist")])
        self.build()
        self.assertEqual(
            query(self.root, "SELECT id, analysis_label, label_source, source_label, ancestry_groups, "
                             "assigned_ancestry_share FROM listed_analyses ORDER BY id"),
            [
                ("OGS-00001:A1", "Waist (females)", "description_table", "Waist", None, None),
                ("OGS-00001:A2", "Waist", "analyses.tsv", None, "East Asian; European", 0.75),
                ("OGS-00001:A3", None, None, None, "Other", None),
                ("OGS-00002:A1", "Waist", "analyses.tsv", None, None, None),
            ],
        )

    def test_a_reviewed_label_replaces_a_source_label_standing_in_for_none(self) -> None:
        self.bundle(label="")
        self.build()
        self.assertEqual(
            query(self.root, "SELECT analysis_label, label_source, label_from_source FROM analyses WHERE analysis_id = 'A1'"),
            [("Waist (females)", "description_table", 0)])

    def test_a_label_the_bundle_already_carries_is_the_bundles(self) -> None:
        self.bundle(label="Waist (females)")
        self.build()
        self.assertEqual(
            query(self.root, "SELECT analysis_label, label_source FROM analyses WHERE analysis_id = 'A1'"),
            [("Waist (females)", "analyses.tsv")])

    def test_a_row_that_no_longer_fits_refuses_the_build_and_keeps_the_served_version(self) -> None:
        self.bundle()
        served = self.build().version
        for fault, change in (
            ("A1's label is 'Hip', not 'Waist'", lambda: self.bundle(label="Hip")),
            ("A2's Assigned Ancestry is 'EAS', not 'EUR'", lambda: self.bundle(assigned_ancestry="EAS")),
            ("A1 is not in the Store", lambda: write_bundle(self.registry, "OGS-00001", rows=[
                analysis_row("A2"), analysis_row("A3")])),
        ):
            with self.subTest(fault):
                shutil.rmtree(self.registry / "OGS-00001")
                change()
                with self.assertRaisesRegex(CatalogError, fault):
                    self.build()
                self.assertEqual((self.root / "catalog" / "current").resolve().name, served)

    def test_a_share_that_is_not_a_mixture_is_refused(self) -> None:
        self.bundle()
        for cell in ("0", "0.0", "1", "nan", "half"):
            with self.subTest(cell):
                self.write(descriptions.ANCESTRY_FILE, descriptions.ANCESTRY_COLUMNS,
                           ["OGS-00001", "A2", "EUR", "European; Other", cell, "fixture", "2026-12-29"])
                with self.assertRaisesRegex(CatalogError, "blank means not known"):
                    self.build()

    def test_a_change_to_a_description_table_gives_a_new_version(self) -> None:
        self.bundle()
        first = self.build().version
        (self.folder / descriptions.LABELS_FILE).unlink()
        self.assertNotEqual(self.build().version, first)
        self.assertEqual(query(self.root, "SELECT analysis_label FROM analyses WHERE analysis_id = 'A1'"), [("Waist",)])

    def test_the_committed_tables_fit_the_committed_bundles(self) -> None:
        """A correction that changes a described Analysis fails here, not when the Catalog is next built."""
        from opengwasdb.model import analyses as opengwasdb_analyses

        committed = descriptions.load(descriptions.directory(paths.REPO_ROOT))
        self.assertEqual((len(committed.labels), len(committed.ancestry)), (161, 338))
        for store_id in {store for store, _ in [*committed.labels, *committed.ancestry]}:
            table = opengwasdb_analyses.read_analyses(paths.REPO_ROOT / "stores" / store_id / "analyses.tsv")
            admitted, _ = release_bundle.partition_membership(table)
            committed.check(store_id, {
                r["analysis_id"]: (r.get("analysis_label") or r.get("source_label"), r.get("assigned_ancestry"))
                for r in admitted})


class YearTest(TempDirCase):
    """The year of each Analysis's paper, study or release, and what the year is (#424)."""

    def setUp(self) -> None:
        super().setUp()
        self.folder = years.directory(self.tmp)
        self.folder.mkdir(parents=True)
        self.write(years.PUBLICATIONS_FILE, years.PUBLICATIONS_COLUMNS, ["111", "2022", "PubMed", "2027-01-01"])
        self.write(years.STUDIES_FILE, years.STUDIES_COLUMNS,
                   ["OGS-00001", "r-2", "2021", "fixture", "2027-01-01"],
                   ["OGS-00001", "r-4", "2021", "fixture", "2027-01-01"])
        self.write(years.RELEASES_FILE, years.RELEASES_COLUMNS, ["OGS-00001", "r-", "2018", "fixture", "2027-01-01"])

    def write(self, name: str, columns: tuple[str, ...], *rows: list[str]) -> None:
        (self.folder / name).write_text("".join("\t".join(r) + "\n" for r in [list(columns), *rows]), encoding="utf-8")

    def bundle(self, *ids: str) -> None:
        pmids = {"r-1": "111", "r-4": "111", "r-5": "999"}
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row(i, publication_pmid=pmids.get(i, "")) for i in ids or ("r-1", "r-2", "r-3", "r-4", "r-5", "x-1")])

    def test_each_row_shows_its_year_and_what_the_year_is(self) -> None:
        self.bundle()
        # Another Store's Analysis of the same id is not of this release.
        write_bundle(self.registry, "OGS-00002", rows=[analysis_row("r-3")])
        self.build()
        self.assertEqual(
            query(self.root, "SELECT id, year, year_kind FROM listed_analyses ORDER BY id"),
            [
                ("OGS-00001:r-1", 2022, "published"),
                ("OGS-00001:r-2", 2021, "recorded"),
                ("OGS-00001:r-3", 2018, "released"),
                # Its paper's year, now that it has one, and not its study's row.
                ("OGS-00001:r-4", 2022, "published"),
                # A paper the table lacks is a gap, never the release's year.
                ("OGS-00001:r-5", None, None),
                ("OGS-00001:x-1", None, None),
                ("OGS-00002:r-3", None, None),
            ])

    def test_without_tables_no_row_has_a_year(self) -> None:
        shutil.rmtree(self.folder)
        self.bundle()
        self.build()
        self.assertEqual(query(self.root, "SELECT DISTINCT year, year_kind FROM analyses"), [(None, None)])

    def test_a_row_that_no_longer_fits_refuses_the_build_and_keeps_the_served_version(self) -> None:
        self.bundle()
        served = self.build().version
        for fault, ids in (("r-4 is not in the Store", ("r-1", "r-2")), ("no Analysis starts with 'r-'", ("x-1",))):
            with self.subTest(fault):
                shutil.rmtree(self.registry / "OGS-00001")
                self.bundle(*ids)
                with self.assertRaisesRegex(CatalogError, fault):
                    self.build()
                self.assertEqual((self.root / "catalog" / "current").resolve().name, served)

    def test_a_row_of_a_store_that_is_not_registered_refuses_the_build(self) -> None:
        self.bundle()
        self.write(years.RELEASES_FILE, years.RELEASES_COLUMNS, ["OGS-00071", "r-", "2018", "fixture", "2027-01-01"])
        with self.assertRaisesRegex(CatalogError, "OGS-00071.*does not hold"):
            self.build()

    def test_an_unreadable_table_refuses_the_build(self) -> None:
        self.bundle()
        good = ["OGS-00001", "r-", "2018", "fixture", "2027-01-01"]
        for fault, rows in (
            ("is not a year", [[*good[:2], "18", *good[3:]]]),
            ("is not a date", [[*good[:4], "January"]]),
            ("blank cell", [[*good[:3], "", good[4]]]),
            ("listed twice", [good, good]),
            ("overlap", [good, ["OGS-00001", "r-3", *good[2:]]]),
        ):
            with self.subTest(fault):
                self.write(years.RELEASES_FILE, years.RELEASES_COLUMNS, *rows)
                with self.assertRaisesRegex(CatalogError, fault):
                    self.build()

    def test_a_change_to_a_year_table_gives_a_new_version(self) -> None:
        self.bundle()
        first = self.build().version
        self.write(years.PUBLICATIONS_FILE, years.PUBLICATIONS_COLUMNS, ["111", "2023", "PubMed", "2027-01-01"])
        self.assertNotEqual(self.build().version, first)
        self.assertEqual(query(self.root, "SELECT year FROM analyses WHERE analysis_id = 'r-1'"), [(2023,)])

    def test_the_committed_tables_fit_the_committed_bundles(self) -> None:
        """A correction that drops a dated study fails here, not when the Catalog is next built."""
        from opengwasdb.model import analyses as opengwasdb_analyses

        committed = years.load(years.directory(paths.REPO_ROOT))
        self.assertEqual((len(committed.studies), len(committed.releases)), (65, 7))
        for store_id in {store for store, _ in [*committed.studies, *committed.releases]}:
            table = opengwasdb_analyses.read_analyses(paths.REPO_ROOT / "stores" / store_id / "analyses.tsv")
            admitted, _ = release_bundle.partition_membership(table)
            committed.check(store_id, {r["analysis_id"] for r in admitted})


class AncestryEstimateTest(TempDirCase):
    """The shares of ancestry an Analysis's allele frequencies were fitted as (#424)."""

    SHARES = f"SELECT id, {', '.join(ancestry_estimates.COLUMNS)} FROM listed_analyses ORDER BY id"
    NONE = (None,) * 7
    #: AFR, AMR, EAS, EUR, MID, NAF, SAS
    MIXED = ["0.807446", "0.0027428", "0", "0.153542", "0", "0.026443", "0.0098256"]
    ROUNDED = (0.8074, 0.0027, 0.0, 0.1535, 0.0, 0.0264, 0.0098)

    def sidecar(self, *rows: tuple[str, str, str, list[str]], store_id: str = "OGS-00001") -> None:
        folder = self.registry / store_id / "sidecars"
        folder.mkdir(exist_ok=True)
        lines = [["analysis_id", "assigned_ancestry", "gate_reason", *ancestry_estimates.COLUMNS]]
        lines += [[analysis, assigned, gate, *shares] for analysis, assigned, gate, shares in rows]
        (folder / "ancestry.tsv").write_text("".join("\t".join(x) + "\n" for x in lines), encoding="utf-8")

    def table(self, *rows: list[str]) -> None:
        folder = ancestry_estimates.directory_of_registry(self.registry)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ancestry_estimates.ESTIMATES_FILE).write_text(
            "".join("\t".join(x) + "\n" for x in [list(ancestry_estimates.ESTIMATES_COLUMNS), *rows]), encoding="utf-8")

    def bundle(self, *ids: str, store_id: str = "OGS-00001", ancestry: str = "AFR") -> None:
        write_bundle(self.registry, store_id, rows=[analysis_row(i, assigned_ancestry=ancestry) for i in ids])

    def test_a_bundles_own_sound_shares_are_shown(self) -> None:
        self.bundle("ok", "poor", "moved", "blank", "unlisted")
        self.sidecar(("ok", "AFR", "ok", self.MIXED), ("poor", "AFR", "residual", self.MIXED),
                     # Its Assigned Ancestry has been corrected since, so these may be another fit's.
                     ("moved", "EUR", "ok", self.MIXED), ("blank", "AFR", "ok", [""] * 7),
                     ("not-in-the-store", "AFR", "ok", self.MIXED))
        self.build()
        self.assertEqual(query(self.root, self.SHARES), [
            ("OGS-00001:blank", *self.NONE), ("OGS-00001:moved", *self.NONE), ("OGS-00001:ok", *self.ROUNDED),
            ("OGS-00001:poor", *self.NONE), ("OGS-00001:unlisted", *self.NONE)])

    def test_the_table_serves_a_store_with_no_sidecar(self) -> None:
        self.bundle("A1", "A2")
        self.bundle("A1", store_id="OGS-00002")
        # No group is dominant enough to assign, which is no fault of the fit.
        self.table(["OGS-00001", "A1", "AFR", "margin", *self.MIXED])
        self.build()
        self.assertEqual(query(self.root, self.SHARES), [
            ("OGS-00001:A1", *self.ROUNDED), ("OGS-00001:A2", *self.NONE), ("OGS-00002:A1", *self.NONE)])

    def test_rows_that_do_not_fit_refuse_the_build_and_keep_the_served_version(self) -> None:
        self.bundle("A1")
        served = self.build().version
        good = ["OGS-00001", "A1", "AFR", "ok", *self.MIXED]
        for fault, rows in (
            ("another Assigned Ancestry for .'A1'", [[*good[:2], "", *good[3:]]]),
            ("OGS-00071.*does not hold", [["OGS-00071", *good[1:]]]),
            ("'A9'.*not in the Store", [["OGS-00001", "A9", *good[2:]]]),
            ("not a sound fit's", [[*good[:3], "residual", *good[4:]]]),
            ("not parts of 1", [[*good[:4], "0.5", *good[5:]]]),
            ("not parts of 1", [[*good[:4], "nan", *good[5:]]]),
            ("could not convert", [[*good[:4], "", *good[5:]]]),
            ("listed twice", [good, good]),
            ("has 3 fields", [good[:3]]),
        ):
            with self.subTest(fault):
                self.table(*rows)
                with self.assertRaisesRegex(CatalogError, fault):
                    self.build()
                self.assertEqual((self.root / "catalog" / "current").resolve().name, served)

    def test_a_store_in_both_places_refuses_the_build(self) -> None:
        self.bundle("A1")
        self.sidecar(("A1", "AFR", "residual", self.MIXED))  # Even one with nothing to show.
        self.table(["OGS-00001", "A1", "AFR", "ok", *self.MIXED])
        with self.assertRaisesRegex(CatalogError, "in its own sidecars/ancestry.tsv"):
            self.build()

    def test_a_header_that_is_wrong_refuses_the_build(self) -> None:
        self.bundle("A1")
        sidecar = self.registry / "OGS-00001" / "sidecars" / "ancestry.tsv"
        self.sidecar(("A1", "AFR", "ok", self.MIXED))
        good = sidecar.read_text(encoding="utf-8")
        for fault, text in (("no column.*ancestry_prop_AFR", good.replace("prop_AFR", "prop_AFRICA")),
                            ("named twice", good.replace("prop_AFR", "prop_AMR"))):
            with self.subTest(fault), self.assertRaisesRegex(CatalogError, fault):
                sidecar.write_text(text, encoding="utf-8")
                self.build()
        # One that recorded no proportions at all is no fault.
        sidecar.write_text("analysis_id\tassigned_ancestry\nA1\tAFR\n", encoding="utf-8")
        self.build()
        self.assertEqual(query(self.root, self.SHARES), [("OGS-00001:A1", *self.NONE)])
        sidecar.unlink()
        self.table()
        table = ancestry_estimates.directory_of_registry(self.registry) / ancestry_estimates.ESTIMATES_FILE
        table.write_text("store_id\n", encoding="utf-8")
        with self.assertRaisesRegex(CatalogError, "the header must be exactly"):
            self.build()

    def test_a_change_to_the_table_gives_a_new_version(self) -> None:
        self.bundle("A1")
        first = self.build().version
        self.table(["OGS-00001", "A1", "AFR", "ok", *self.MIXED])
        self.assertNotEqual(self.build().version, first)

    def test_the_committed_estimates_fit_the_committed_bundles(self) -> None:
        from opengwasdb.model import analyses as opengwasdb_analyses

        committed = ancestry_estimates.load(ancestry_estimates.directory(paths.REPO_ROOT))
        self.assertEqual({store: len(rows) for store, rows in committed.table.items()},
                         {"OGS-00012": 1669, "OGS-00013": 1368, "OGS-00014": 1053, "OGS-00015": 241, "OGS-00016": 1691})
        for store_id in sorted({"OGS-00006", "OGS-00011", *committed.table}):
            bundle = paths.REPO_ROOT / "stores" / store_id
            admitted, _ = release_bundle.partition_membership(opengwasdb_analyses.read_analyses(bundle / "analyses.tsv"))
            assigned = {r["analysis_id"]: r.get("assigned_ancestry") or None for r in admitted}
            found = committed.of_bundle(store_id, bundle, assigned)
            for analysis_id, ancestry in assigned.items():
                shares = found.get(analysis_id)
                if shares and ancestry:
                    top = ancestry_estimates.GROUPS[shares.index(max(shares))]
                    self.assertEqual(top, ancestry, analysis_id)


class CorrectionsTest(TempDirCase):
    """What was checked, corrected and left out (#424)."""

    def sidecar(self, name: str, header: str, *rows: str) -> None:
        folder = self.registry / "OGS-00001" / "sidecars"
        folder.mkdir(exist_ok=True)
        (folder / name).write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")

    def corrections(self, entries: Any) -> None:
        path = self.registry / "OGS-00001" / "validation.yaml"
        record = yaml.safe_load(path.read_text(encoding="utf-8"))
        record["effect_scale_corrections"] = entries
        path.write_text(yaml.safe_dump(record), encoding="utf-8")

    def test_repairs_and_published_corrections_are_given_once_in_order(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row(a) for a in ("A1", "A2", "A3")])
        self.sidecar("source_repairs.tsv", "analysis_id\trepair\tfault\toriginal_sha256\tsha256\tparameters",
                     f"A1\tlinear_0_1\tlinear_0_1\t{'0' * 64}\t{'a' * 64}\t{{\"case_fraction\":0.25}}",
                     f"A2\treverse_effects\teffects_for_the_other_allele\t{'0' * 64}\t{'a' * 64}\t")
        self.corrections([
            {"release_id": "R2", "rescaled": [{"analysis_id": "A1", "basis": "linear_0_1"},
                                              {"analysis_id": "A2", "basis": "correct_sd"}]},
            {"release_id": "R3", "rescaled": [{"analysis_id": "A2", "basis": "undo_estimate"},
                                              {"analysis_id": "gone", "basis": "undo_sd"}]}])
        # A reviewed table is not a published correction.
        (self.registry / "OGS-00001" / "corrections").mkdir()
        (self.registry / "OGS-00001" / "corrections" / "t.tsv").write_text("analysis_id\tbasis\nA3\tundo_sd\n", encoding="utf-8")
        self.build()
        self.assertEqual(query(self.root, "SELECT analysis_id, corrections FROM listed_analyses ORDER BY id"), [
            ("A1", "linear_0_1"), ("A2", "reverse_effects correct_sd undo_estimate"), ("A3", None)])

    def test_a_malformed_record_of_corrections_refuses_the_store(self) -> None:
        for entries, fault in (("none", "not a list"), ([{"rescaled": [{"analysis_id": "A1"}]}], "without an analysis_id"),
                               ([{"rescaled": [{"analysis_id": "A1", "basis": ""}]}], "a known basis"),
                               ([{"rescaled": [{"analysis_id": "A1", "basis": ["undo_sd"]}]}], "a known basis"),
                               ([{"rescaled": 7}], "not a list"), ([{"rescaled": False}], "not a list")):
            write_bundle(self.registry, "OGS-00001")
            write_bundle(self.registry, "OGS-00002")
            self.corrections(entries)
            self.build()
            bad, good = query(self.root, "SELECT decision, reason FROM selection ORDER BY store_id")
            self.assertEqual((bad[0], good[0]), ("refused", "listed"))
            self.assertIn(fault, bad[1])

    def test_a_row_an_increment_published_after_a_correction_is_its_own(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("kept"), analysis_row("replaced")])
        entries = [{"release_id": r, "rescaled": [{"analysis_id": a, "basis": basis} for a in ("kept", "replaced")]}
                   for r, basis in (("R2", "divide_sd"), ("R4", "labels_only"))]
        self.corrections(entries)
        # R2 was published before the Store's one increment, R4 after it.
        with mock.patch("ogstores.increment.correction_placements", return_value=([], list(zip(entries, (0, 1))))), \
                mock.patch("ogstores.increment.row_publications", return_value={"replaced": 1}):
            self.build()
        self.assertEqual(
            query(self.root, "SELECT analysis_id, corrections, effect_scale_note FROM listed_analyses ORDER BY id"),
            [("kept", "divide_sd labels_only", "per SD, estimated from the study's SEs"), ("replaced", "labels_only", None)])

    def test_a_source_on_grch37_is_named_whoever_lifted_it(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row("A1", source_genome_build="GRCh37"), analysis_row("A2", source_genome_build="GRCh38"),
            analysis_row("A3", source_genome_build="GRCh38"), analysis_row("A4", source_genome_build="hg19")])
        header = "\t".join(release_bundle.SOURCE_LIFTS_COLUMNS)
        sums = ["0" * 64, "a" * 64, "1" * 64, "2" * 64, "3" * 64]
        self.sidecar("source_lifts.tsv", header, "\t".join(["A3", *sums, "converter 1", "10", "0", "{}", "4" * 64]))
        self.build()
        self.assertEqual(query(self.root, "SELECT analysis_id, lifted_from FROM analyses ORDER BY id"),
                         [("A1", "GRCh37"), ("A2", None), ("A3", "GRCh37"), ("A4", "GRCh37")])

    def test_the_checks_are_the_built_stores(self) -> None:
        columns = ("eaf_orientation", "effect_consistency", "effect_consistency_reason", "completion_median_pearson_r")
        write_bundle(self.registry, "OGS-00001")
        write_store_analyses(self.root, "OGS-00001", [
            dict(zip(("analysis_id", *columns), ("A1", "passed", "skipped", "too_few_rows", "0.98"))),
            dict(zip(("analysis_id", *columns), ("A2", "unverified", "passed", "", "")))], columns=columns)
        self.build()
        self.assertEqual(query(self.root, f"SELECT {', '.join(columns)} FROM analyses ORDER BY id"),
                         [("passed", "skipped", "too_few_rows", 0.98), ("unverified", "passed", None, None)])

    def test_the_analyses_left_out_are_counted_by_reason(self) -> None:
        out = [analysis_row(a, exclude_from_build="true") for a in ("X1", "X2", "X3")]
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), *out])
        write_bundle(self.registry, "OGS-00002")
        self.sidecar("exclusions.tsv", "analysis_id\treason", "X1\torientation_failure", "X2\tmis_scaled_z", "X3\tmis_scaled_z",
                     "A1\torientation_failure")  # since admitted
        self.build()
        self.assertEqual(query(self.root, "SELECT * FROM exclusions ORDER BY reason"),
                         [("OGS-00001", "mis_scaled_z", 2), ("OGS-00001", "orientation_failure", 1)])
        for lines in (("analysis_id\treason", "X1\tmis_scaled_z", "X1\tmis_scaled_z"), ("analysis_id\tcategory",),
                      ("analysis_id\treason\treason", "X1\ta\tb"), ("analysis_id\treason", "X1\t" + "x" * 200_000)):
            with self.subTest(lines[0]):
                self.sidecar("exclusions.tsv", *lines)
                self.build()
                self.assertEqual(query(self.root, "SELECT store_id, decision FROM selection ORDER BY store_id"),
                                 [("OGS-00001", "refused"), ("OGS-00002", "listed")])


class HitCountTest(TempDirCase):
    def test_the_hit_and_imputed_counts_are_the_built_stores(self) -> None:
        columns = ("n_hits_5e8", "n_hits_5e6", "n_hits_5e4", "completion_n_imputed_total")
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A2")])
        write_store_analyses(self.root, "OGS-00001", [
            {"analysis_id": "A1", "n_hits_5e8": "0", "n_hits_5e6": "3", "n_hits_5e4": "40",
             "completion_n_imputed_total": "9"},
            {"analysis_id": "A2", "n_hits_5e8": "1", "n_hits_5e6": "2", "n_hits_5e4": "3",
             "completion_n_imputed_total": ""}], columns=columns)
        self.build()
        self.assertEqual(query(self.root, f"SELECT {', '.join(columns)} FROM analyses ORDER BY id"),
                         [(0, 3, 40, 9), (1, 2, 3, None)])


class BuiltStoreCase(TempDirCase):
    """A small built Hybrid, and what `pixi run silhouettes` and the Catalog make of it (#424)."""

    ROWS = "SELECT id, bins FROM silhouettes ORDER BY id"
    LEADS = "SELECT id, leads FROM silhouettes ORDER BY id"

    def store(self, **manifest: Any) -> Path:
        """A built Hybrid with a Dense component: its overflow and its panel rows interleave on one axis."""
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A2"), analysis_row("A3")])
        store = write_store_analyses(
            # Not in the order of `analysis_index`, which alone places a row.
            self.root, "OGS-00001", [{"analysis_id": a, "analysis_index": i, "n_hits_5e4": n, "n_loci_5e8": loci,
                                      "completion_n_imputed_total": imputed}
                                     for i, a, n, loci, imputed in ((2, "A3", 2, "", ""), (0, "A1", 4, 2, 1), (1, "A2", 0, 0, 0))],
            columns=("analysis_index", "completion_n_imputed_total", "n_loci_5e8", "n_hits_5e4")).parent
        (store / "manifest.json").write_text(json.dumps({
            "release_id": "OGS-00001", "primary_layout": "hybrid", "association_coverage": "gwas",
            "reference_assembly": "GRCh38", "format_version": "0.4.0",
            "clumps": {"tier": "p_5e_08", "configuration": "default"},
            "provenance": {"completion": {"ld_panel_id": "OGL-00007"}}, **manifest}), encoding="utf-8")
        # Chromosome 1 at 1, 6,000,000 and 6,000,001; 2 at 5; X at 7; Y at 9, which is not drawn.
        np.save(store / "variant_position.npy", np.array([1, 6_000_000, 6_000_001, 5, 7, 9], dtype=np.uint32))
        np.save(store / "variant_position_chromosomes.npy", np.array([b"1", b"2", b"X", b"Y"]))
        np.save(store / "variant_position_chromosome_offsets.npy", np.array([0, 3, 4, 5, 6]))
        self.tier(store, [0, 2, 2, 3], [0, 1, 5], [-4.0, 5.6, 30.0])
        (store / "dense").mkdir(exist_ok=True)
        np.save(store / "dense" / "dense_to_shared.npy", np.array([2, 3, 4]))
        self.tier(store / "dense", [0, 2, 2, 3], [0, 2, 1], [6.0, 60.0, -3.6])
        # The strict tier: A1's rows are X's and chromosome 1's second slice in the Dense Component, then one
        # in the overflow that leads itself, as its third row. A3 is not clumped.
        self.clumps(store / "dense", [0, 2, 2, 2], [0, 2], [2, 1])
        self.clumps(store, [0, 1, 1, 2], [1, 5], [2, -2])
        # Z itself: A1 holds two of the panel's three variants and three of four overflow rows, one of them imputed.
        gone = make_silhouettes.MISSING_Z
        empty = zarr.config.set({"array.write_empty_chunks": True})  # as a last row at the first variant would be
        self.addCleanup(empty.__exit__, None, None, None)
        zarr.open_group(store / "dense" / "data.zarr", mode="a").create_array(
            "z", data=np.array([[60, 0, gone], [600, gone, -36], [gone, gone, 1]], dtype=np.int16), chunks=(2, 2), overwrite=True)
        none = imputation.R2_NONE
        self.scores(store / "dense", [[none, none, none], [127, none, none], [none, none, none]], [0.3, 0.995, np.nan])
        ragged = zarr.open_group(store / "data.zarr", mode="a").create_group("ragged", overwrite=True)
        ragged.create_array("offsets", data=np.array([0, 4, 4, 5], dtype=np.int64))
        ragged.create_array("z", data=np.array([-40, 56, gone, 2, 300], dtype=np.int16), chunks=(2,))
        ragged.create_array("variant_index", data=np.array([0, 1, 3, 5, 0], dtype=np.int32), chunks=(2,))
        return store

    @staticmethod
    def scores(component: Path, codes: list, frequency: list[float], group: str = "") -> None:
        plane = zarr.open_group(component / "data.zarr", mode="a").require_group(group) if group else zarr.open_group(component / "data.zarr", mode="a")
        plane.create_array("r2_pred", data=np.array(codes, dtype=np.uint8), chunks=(2,) * np.ndim(codes),
                           fill_value=imputation.R2_NONE, overwrite=True)
        plane.create_array("eaf_reference", data=np.array(frequency, dtype=np.float32), overwrite=True)

    @staticmethod
    def clumps(component: Path, offsets: list[int], variants: list[int], lead: list[int]) -> None:
        group = zarr.open_group(component / "data.zarr", mode="a").create_group("top_hits/p_5e_08", overwrite=True)
        group.create_array("analysis_offsets", data=np.array(offsets, dtype=np.uint64))
        group.create_array("variant_index", data=np.array(variants, dtype=np.uint32))
        group.create_array("clumps/default/lead", data=np.array(lead, dtype=np.int32))

    @staticmethod
    def tier(component: Path, offsets: list[int], variants: list[int], z: list[float]) -> None:
        group = zarr.open_group(component / "data.zarr", mode="a").create_group("top_hits/p_5e_04", overwrite=True)
        for name, values in (("analysis_offsets", np.array(offsets, dtype=np.uint64)),
                             ("variant_index", np.array(variants, dtype=np.uint32)),
                             ("z", np.array(z, dtype=np.float32))):
            group.create_array(name, data=values)

    def make(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = make_silhouettes.main(
                ["--registry", str(self.registry), "--artifact-root", str(self.root), *args])
        return code, out.getvalue()

    def rows(self, sql: str = ROWS) -> dict[str, dict[int, int]]:
        found = {}
        for analysis, blob in query(self.root, sql):
            held = zlib.decompress(blob)
            self.assertEqual(len(held), silhouettes.N_BINS)
            found[analysis] = {i: v for i, v in enumerate(held) if v}
        return found


class SilhouetteTest(BuiltStoreCase):
    """Manhattan silhouettes, read from a built Store's Top Hits and carried by the Catalog (#424)."""

    def test_each_slice_holds_its_strongest_association_from_both_components(self) -> None:
        self.store()
        self.assertEqual(self.make()[0], 0)
        self.build()
        x = silhouettes.N_BINS - silhouettes.BINS_OF["X"]
        two = silhouettes.BINS_OF["1"]
        # -log10 P of |z| 5.6, 6, 60 and 3.6: 7.669, 8.704, 783.8 and 3.498.
        self.assertEqual(self.rows(), {
            "OGS-00001:A1": {0: round(7.669 * 6), 1: round(8.704 * 6), x: round((10 + 10 * math.log10(78.38)) * 6)},
            "OGS-00001:A2": {},
            "OGS-00001:A3": {two: round(3.498 * 6)},
        })
        # A1's leads: X's row in the Dense Component, and the overflow's, which follows the Dense rows.
        self.assertEqual(self.rows(self.LEADS), {"OGS-00001:A1": {0: 1, x: 1}, "OGS-00001:A2": {}, "OGS-00001:A3": {}})

    def test_observed_associations_are_those_held_less_the_imputed(self) -> None:
        self.store()
        self.build()
        counts = "SELECT analysis_id, n_observed FROM analyses ORDER BY 1"
        self.assertEqual(query(self.root, counts), [("A1", None), ("A2", None), ("A3", None)])
        for band in (make_silhouettes.BAND_ROWS, 2):  # in one band, and with an Analysis's rows over three
            with mock.patch.object(make_silhouettes, "BAND_ROWS", band):
                self.assertEqual(self.make("--force")[0], 0)
            self.build()
            self.assertEqual(query(self.root, counts), [("A1", 4), ("A2", 1), ("A3", 3)])
        self.assertEqual(query(self.root, "SELECT completion_panel FROM stores"), [("OGL-00007",)])

    def test_a_store_that_holds_fewer_associations_than_it_imputed_is_refused(self) -> None:
        store = self.store()
        zarr.open_group(store / "data.zarr", mode="a")["ragged/z"][:] = make_silhouettes.MISSING_Z
        zarr.open_group(store / "dense" / "data.zarr", mode="a")["z"][:] = make_silhouettes.MISSING_Z
        self.assertIn("completion_n_imputed_total", self.make()[1])

    def test_a_z_that_lost_a_part_or_does_not_fit_its_offsets_is_refused(self) -> None:
        store = self.store()
        shutil.rmtree(store / "data.zarr" / "ragged" / "z" / "c" / "1", ignore_errors=True)
        (store / "data.zarr" / "ragged" / "z" / "c" / "1").unlink(missing_ok=True)
        self.assertIn("part of its Z is lost", self.make()[1])
        store = self.store()
        zarr.open_group(store / "data.zarr", mode="a")["ragged/offsets"][:] = [1, 4, 4, 5]
        self.assertIn("offsets do not fit", self.make()[1])

    def test_a_panel_recorded_by_its_digest_alone_names_no_row(self) -> None:
        self.store(provenance={"completion": {"ld_panel_id": "sha256:0123"}})
        self.build()
        self.assertEqual(query(self.root, "SELECT completion_panel FROM stores"), [(None,)])

    def test_clumps_the_store_does_not_declare_are_not_read(self) -> None:
        self.store(clumps=None)
        self.assertEqual(self.make()[0], 0)
        self.build()
        self.assertEqual(self.rows(self.LEADS), {"OGS-00001:A1": {}, "OGS-00001:A2": {}, "OGS-00001:A3": {}})
        self.assertTrue(self.rows()["OGS-00001:A1"])

    def test_the_layout_says_how_to_draw_the_rows(self) -> None:
        self.build()
        told = json.loads(query(self.root, "SELECT value FROM catalog_meta WHERE key = 'silhouette_layout'")[0][0])
        self.assertEqual(sum(n for _, n in told["chromosomes"]), silhouettes.N_BINS)

    def test_a_store_written_since_has_none_until_they_are_made_again(self) -> None:
        store = self.store()
        self.make()
        first = self.build().version
        self.assertIn("up to date", self.make()[1])
        manifest = json.loads((store / "manifest.json").read_text())
        (store / "manifest.json").write_text(json.dumps({**manifest, "created_at": "later"}), encoding="utf-8")
        self.assertNotEqual(self.build().version, first)
        self.assertEqual(self.rows(), {})
        self.make()
        self.build()
        self.assertEqual(len(self.rows()), 3)
        # Rebuilding the Top-Hit Index in place recounts `analyses.tsv` and leaves the manifest.
        (store / "analyses.tsv").write_text((store / "analyses.tsv").read_text() + "\n", encoding="utf-8")
        self.build()
        self.assertEqual(self.rows(), {})

    def test_a_later_release_on_disk_gives_the_registered_one_none(self) -> None:
        self.store(release_id="OGS-00001-later")
        self.make()
        self.build()
        self.assertEqual(self.rows(), {})

    def test_a_cis_store_has_counts_alone_and_unbuilt_and_older_ones_nothing(self) -> None:
        store = self.store(association_coverage="cis")
        write_bundle(self.registry, "OGS-00002")
        code, said = self.make()
        self.assertEqual((code, "OGS-00002: not built here" in said), (0, True))
        self.build()
        self.assertEqual(self.rows(), {})
        self.assertEqual(query(self.root, "SELECT SUM(n_observed) FROM analyses"), [(8,)])
        silhouettes.path_of(self.root, "OGS-00001").unlink()
        manifest = json.loads((store / "manifest.json").read_text())
        (store / "manifest.json").write_text(json.dumps(
            {**manifest, "association_coverage": "gwas", "format_version": "0.3.2"}), encoding="utf-8")
        self.assertIn("format before 0.4.0", self.make()[1])
        self.assertFalse(silhouettes.path_of(self.root, "OGS-00001").exists())

    def test_what_cannot_be_read_fails_and_writes_nothing(self) -> None:
        store = self.store(reference_assembly="GRCh37")
        self.assertEqual(self.make()[0], 1)
        shutil.rmtree(store)
        store = self.store()
        # What Zarr reads for a lost chunk of `z`, and of `variant_index`.
        for variants, z in (([0, 1, 5], [-4.0, 0.0, 30.0]), ([0, 0, 5], [-4.0, 5.0, 30.0])):
            self.tier(store, [0, 2, 2, 3], variants, z)
            code, said = self.make()
            self.assertEqual((code, "no Top Hits" in said), (1, True))
        # A tier with fewer hits than `analyses.tsv` counts.
        self.tier(store, [0, 1, 1, 2], [0, 5], [-4.0, 30.0])
        self.assertIn("n_hits_5e4", self.make()[1])
        # A lost chunk of `analysis_offsets`, and rows past the last offset.
        self.tier(store, [0, 0, 0, 0], [0, 1, 5], [-4.0, 5.0, 30.0])
        self.assertIn("offsets do not count", self.make()[1])
        self.tier(store, [0, 2, 2, 3], [0, 1, 5, 5], [-4.0, 5.0, 30.0, 40.0])
        self.assertIn("offsets do not count", self.make()[1])
        self.assertEqual(self.make("--store", str(self.root / "OGS-00001"))[0], 1)
        self.tier(store, [0, 2, 2, 3], [0, 1, 5], [-4.0, 5.0, 30.0])
        self.tier(store, [0, 2, 2, 3], [0, 1, 5], [-4.0, 5.6, 30.0])
        # Clumps that are not those `analyses.tsv` counts, then a lead where no Top Hit is as strong.
        self.clumps(store, [0, 1, 1, 2], [1, 5], [0, -2])
        self.assertIn("n_loci_5e8", self.make()[1])
        self.clumps(store, [0, 1, 1, 2], [3, 5], [2, -2])
        self.assertIn("no Top Hit does", self.make()[1])
        self.clumps(store, [0, 1, 1, 2], [1, 5], [2, -2])
        whole = (store / "analyses.tsv").read_text()
        (store / "analyses.tsv").write_text(whole.rstrip("\n").rpartition("\t")[0] + "\n", encoding="utf-8")
        self.assertIn("OGS-00001: silhouettes failed", self.make()[1])
        (store / "analyses.tsv").write_text(whole, encoding="utf-8")
        (store / "variant_position.npy").unlink()
        self.assertEqual(self.make()[0], 1)
        self.assertFalse(silhouettes.path_of(self.root, "OGS-00001").exists())

    def test_a_staged_run_never_writes_through_a_link(self) -> None:
        self.store()
        served = self.tmp / "served"
        served.mkdir()
        (self.root / "catalog").symlink_to(served)
        with unittest.mock.patch.object(paths, "staged_roots", return_value=(self.root, self.registry)):
            code, said = self.make("--stage")
        self.assertEqual((code, "refused" in said, list(served.iterdir())), (1, True, []))

    def test_a_file_without_every_part_is_out_of_date(self) -> None:
        self.store()
        self.make()
        path = silhouettes.path_of(self.root, "OGS-00001")
        with np.load(path) as held:
            parts = {name: held[name] for name in held.files if name != "observed"}
        np.savez_compressed(path, **parts)
        self.build()
        self.assertEqual(self.rows(), {})
        self.assertNotIn("silhouettes up to date", self.make()[1])

    def test_an_unrelated_file_is_refused(self) -> None:
        unrelated = io.BytesIO()
        np.savez_compressed(unrelated, other=np.zeros(3))
        with self.assertRaisesRegex(ValueError, "not a silhouettes file"):
            silhouettes.current(unrelated.getvalue(), b"", b"")

    def test_a_damaged_file_refuses_the_build(self) -> None:
        self.store()
        self.make()
        path = silhouettes.path_of(self.root, "OGS-00001")
        path.write_bytes(path.read_bytes()[:200])
        with self.assertRaisesRegex(CatalogError, "not a silhouettes file"):
            self.build()
        self.make()
        self.build()
        self.assertEqual(len(self.rows()), 3)


class ImputationTest(BuiltStoreCase):
    """`r2_pred` by the panel's minor allele frequency, read from a built Store and carried by the Catalog (#424)."""

    QUALITY = "SELECT id, maf_from, maf_to, n, r2_mean, r2_p5, r2_p25, r2_p50, r2_p75, r2_p95 FROM imputation_quality ORDER BY 1, 2"

    def imputed(self, *counts: int) -> None:
        path = self.root / "OGS-00001" / "store.opengwasdb" / "analyses.tsv"
        rows = list(csv.DictReader(io.StringIO(path.read_text()), delimiter="\t"))
        for row in rows:
            row["completion_n_imputed_total"] = str(counts[int(row["analysis_index"])])
        text = io.StringIO()
        writer = csv.DictWriter(text, rows[0].keys(), delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        path.write_text(text.getvalue(), encoding="utf-8")

    def test_a_hybrids_scores_are_summarised_by_the_minor_allele_of_its_panel(self) -> None:
        self.store()
        self.assertEqual(self.make()[0], 0)
        self.build()
        # A1's one imputed association: a panel frequency of 0.995, so 0.005 for the minor allele.
        expected = [("OGS-00001:A1", 0.005, 0.01, 1, *[0.5] * 6)]
        self.assertEqual(query(self.root, self.QUALITY), expected)
        # A large plane is read by processes, to the same end.
        imputation.path_of(self.root, "OGS-00001").unlink()
        with mock.patch.object(make_silhouettes, "LARGE_PLANE", 0):
            self.make("--workers", "2")
        self.build()
        self.assertEqual(query(self.root, self.QUALITY), expected)

    def test_a_ragged_stores_scores_follow_its_offsets(self) -> None:
        store = self.store(primary_layout="ragged")
        group = zarr.open_group(store / "data.zarr", mode="a")["ragged"]
        group["variant_index"][:] = [0, 1, 2, 3, 0]
        group["z"][:] = [-40, 56, 7, 2, 300]  # an association has a score only where it has a Z
        none = imputation.R2_NONE
        self.scores(store, [254, none, 1, 127, 254], [0.3, 0.3, 0.25, 0.0005, 0.3, 0.3], "ragged")
        self.imputed(3, 0, 1)
        for variants in ([0, 1, 1, 3, 0], [-1, 1, 2, 3, 0], [0, 1, 2, 6, 0]):
            group["variant_index"][:] = variants
            for band in (make_silhouettes.BAND_ROWS, 2):  # the first is out of order within a band of 2, and then across two
                with mock.patch.object(make_silhouettes, "BAND_ROWS", band):
                    self.assertIn("out of order, or not on its axis", self.make("--force")[1])
        group["variant_index"][:] = [0, 1, 2, 3, 0]
        for band in (make_silhouettes.BAND_ROWS, 2):
            with mock.patch.object(make_silhouettes, "BAND_ROWS", band):
                self.assertIn("coverage read", self.make("--force")[1])  # which counts the scores too
            self.build()
            self.assertEqual(query(self.root, self.QUALITY), [
                ("OGS-00001:A1", 0.0, 0.001, 1, *[0.5] * 6),
                ("OGS-00001:A1", 0.2, 0.5, 2, 0.502, 0.0039, 0.0039, 0.0039, 1.0, 1.0),
                ("OGS-00001:A3", 0.2, 0.5, 1, *[1.0] * 6)])

    def test_scores_that_do_not_fit_the_store_are_refused_and_leave_its_silhouettes(self) -> None:
        store, none = self.store(), imputation.R2_NONE
        for codes, frequency, fault in (
                ([[none] * 3] * 3, [0.3, 0.3, 0.3], "completion_n_imputed_total"),
                ([[127, none, none], [none] * 3, [none] * 3], [np.nan, 0.3, 0.3], "no panel frequency"),
                ([[127, none, none], [none] * 3, [none] * 3], [0, 0.3, 0.3], "no panel frequency"),
                ([[0, none, none], [none] * 3, [none] * 3], [0.3, 0.3, 0.3], "a score of 0"),
                ([[127, none, none], [none] * 3], [0.3, 0.3, 0.3], "its r2_pred is")):
            with self.subTest(fault):
                self.scores(store / "dense", codes, frequency)
                code, said = self.make("--force")
                self.assertEqual((code, fault in said, "silhouettes read for 3" in said), (1, True, True))
        shutil.rmtree(store / "dense" / "data.zarr" / "r2_pred")
        self.assertIn("no r2_pred", self.make()[1])
        self.build()
        self.assertEqual((query(self.root, self.QUALITY), len(self.rows())), ([], 3))

    def test_a_store_with_nothing_imputed_has_no_file(self) -> None:
        store, none = self.store(), imputation.R2_NONE
        self.scores(store / "dense", [[none] * 3] * 3, [0.3] * 3)
        self.imputed(0, 0, 0)
        code, said = self.make()
        self.assertEqual((code, "nothing was imputed" in said), (0, True))
        self.assertFalse(imputation.path_of(self.root, "OGS-00001").exists())

    def test_summaries_are_the_store_on_disks_and_a_damaged_file_refuses_the_build(self) -> None:
        store = self.store()
        self.make()
        first = self.build().version
        path = imputation.path_of(self.root, "OGS-00001")
        whole = path.read_bytes()
        array = io.BytesIO()
        np.save(array, np.zeros(3))
        for damaged in (whole[:200], array.getvalue()):
            path.write_bytes(damaged)
            with self.assertRaisesRegex(CatalogError, "not an imputation file"):
                self.build()
        path.unlink()
        self.assertNotEqual(self.build().version, first)
        path.write_bytes(whole)
        self.assertEqual(self.build().version, first)
        (store / "analyses.tsv").write_text((store / "analyses.tsv").read_text() + "\n", encoding="utf-8")
        self.build()
        self.assertEqual(query(self.root, self.QUALITY), [])

    def test_bands_start_at_their_edge_and_take_either_allele(self) -> None:
        frequency = np.array([0, 0.0005, 0.001, 0.999, 0.02, 0.5, 0.9, 1, np.nan, 1.5])
        self.assertEqual(imputation.band_of(frequency).tolist(), [9, 0, 1, 1, 5, 8, 7, 9, 9, 9])

    def test_a_percentile_is_the_least_score_that_share_do_not_pass(self) -> None:
        counts = np.zeros((1, imputation.N_BANDS, imputation.R2_NONE), dtype=np.int64)
        counts[0, 3, 1:101] = 1
        found = imputation.summarise(["A1"], counts)
        self.assertEqual(found.percentiles[0, 3].tolist(), [5, 25, 50, 75, 95])
        self.assertAlmostEqual(found.mean[0, 3], 50.5 / 254)
        self.assertEqual((found.n[0].tolist().count(0), found.mean[0, 0]), (8, 0))


class CoverageTest(BuiltStoreCase):
    """Regions with almost no observed associations, counted from a built Store and carried by the Catalog (#424)."""

    def held(self) -> coverage.Coverage:
        with np.load(coverage.path_of(self.root, "OGS-00001")) as held:
            return coverage.Coverage(held["analysis_ids"].tolist(), held["counts"], held["autosomal"], held["observed"])

    def test_observed_associations_are_counted_by_block_from_both_components(self) -> None:
        self.store()
        at = list(zip(coverage.blocks().chromosome, coverage.blocks().start.tolist()))
        for processes, band in ((1 << 30, make_silhouettes.BAND_ROWS), (0, 2)):
            with (mock.patch.object(make_silhouettes, "LARGE_PLANE", processes),
                  mock.patch.object(make_silhouettes, "BAND_ROWS", band)):
                self.assertEqual(self.make("--force", "--workers", "2")[0], 0)
            found = self.held()
            # A1: overflow at chromosome 1's 1 and 6,000,000 and on Y; the panel's 6,000,001, and an imputed one on 2.
            # A2: the panel's 6,000,001, with a Z of 0. A3: overflow at 1; the panel's on 2 and X.
            self.assertEqual({(a, *at[b]): n for (a, b), n in np.ndenumerate(found.counts) if n},
                             {(0, "1", 0): 1, (0, "1", 5): 1, (0, "1", 6): 1, (1, "1", 6): 1, (2, "1", 0): 1, (2, "2", 0): 1})
            self.assertEqual((found.autosomal.tolist(), found.observed.tolist()), ([3, 1, 2], [4, 1, 3]))

    def test_the_silhouettes_take_its_counts_and_a_store_of_regions_has_none(self) -> None:
        store = self.store()
        with mock.patch.object(make_silhouettes, "observed_counts", side_effect=AssertionError):
            self.assertEqual(self.make()[0], 0)
        self.build()
        self.assertEqual(query(self.root, "SELECT * FROM coverage ORDER BY 1")[0][:3],
                         ("OGS-00001:A1", 0, 0))  # three associations are too few to tell
        manifest = json.loads((store / "manifest.json").read_text())
        (store / "manifest.json").write_text(json.dumps({**manifest, "association_coverage": "signals_only"}))
        self.assertIn("coverage not made: it does not cover the genome", self.make()[1])
        self.build()
        self.assertEqual(query(self.root, "SELECT * FROM coverage"), [])

    def test_a_store_whose_scores_or_axis_do_not_fit_is_refused(self) -> None:
        store, none = self.store(), imputation.R2_NONE
        self.scores(store / "dense", [[none] * 3] * 3, [0.3] * 3)
        self.assertIn("coverage failed", self.make()[1])
        self.scores(store / "dense", [[none] * 3, [127, none, none], [none] * 3], [0.3] * 3)
        zarr.open_group(store / "data.zarr", mode="a")["ragged/variant_index"][:] = [0, 1, 3, 6, 0]
        self.assertIn("not on its axis", self.make()[1])
        zarr.open_group(store / "data.zarr", mode="a")["ragged/variant_index"][:] = [0, 0, 0, 5, 0]  # out of order
        self.assertIn("coverage failed", self.make()[1])
        zarr.open_group(store / "data.zarr", mode="a")["ragged/variant_index"][:] = [0, 1, 3, 5, 0]
        lost = store / "data.zarr" / "ragged" / "variant_index" / "c" / "2"  # one row, of one Analysis, at the first variant
        shutil.rmtree(lost) if lost.is_dir() else lost.unlink()
        self.assertIn("variant_index is lost", self.make()[1])

    def test_scores_are_checked_alike_whichever_files_are_made(self) -> None:
        store, none = self.store(), imputation.R2_NONE
        dense = zarr.open_group(store / "dense" / "data.zarr", mode="a")
        score = dense["r2_pred"][:]
        dense.create_array("r2_pred", data=score, chunks=dense["r2_pred"].chunks, fill_value=254, overwrite=True)
        self.assertIn("filled with 254", self.make()[1])
        dense.create_array("r2_pred", data=score, chunks=dense["z"].chunks, fill_value=none, overwrite=True)
        dense.create_array("eaf_reference", data=np.full(4, 0.3, dtype=np.float32), overwrite=True)
        self.assertIn("4 panel frequencies, not 3", self.make()[1])

    def test_each_plane_is_read_once_and_gives_the_same_summaries(self) -> None:
        self.store()
        self.assertEqual(self.make()[0], 0)
        made = [kind.path_of(self.root, "OGS-00001") for kind in (silhouettes, imputation)]
        together = [dict(np.load(path)) for path in made]
        with mock.patch.object(make_silhouettes, "read_coverage", return_value=None):
            coverage.path_of(self.root, "OGS-00001").unlink()
            self.assertEqual(self.make("--force")[0], 0)
        for one, path in zip(together, made):
            apart = np.load(path)
            self.assertEqual({k: v.tolist() for k, v in one.items()}, {k: apart[k].tolist() for k in apart})
        with (mock.patch.object(make_silhouettes, "block_counts", side_effect=AssertionError),
              mock.patch.object(make_silhouettes, "observed_counts", side_effect=AssertionError)):
            self.assertEqual(self.make("--force")[0], 0)

    def test_counts_of_a_store_since_replaced_are_not_taken(self) -> None:
        store = self.store()
        self.make()
        metadata = make_silhouettes._metadata(store)
        held = lambda found: make_silhouettes._held(coverage, self.root, "OGS-00001", found)
        self.assertIsNotNone(held(metadata))
        self.assertIsNone(held((metadata[0] + b" ", metadata[1])))

    def test_a_build_without_it_says_so_and_changed_shares_make_a_new_version(self) -> None:
        self.store()
        self.make()
        first = self.build().version
        changed = self.root / "blocks.tsv"
        text = coverage.BLOCKS_TSV.read_text()
        changed.write_text(text)
        with mock.patch.object(coverage, "BLOCKS_TSV", changed):
            self.assertEqual(self.build().version, first)
            changed.write_text(text.replace(text.splitlines()[1], "1\t0\t1.0e-04"))
            self.assertIn("coverage up to date", self.make()[1])
            self.assertNotEqual(self.build().version, first)
        out = io.StringIO()
        coverage.path_of(self.root, "OGS-00001").unlink()
        with contextlib.redirect_stdout(out):
            cli.main(["--registry", str(self.registry), "--artifact-root", str(self.root)])
        self.assertIn("not checked for gaps in coverage: OGS-00001", out.getvalue())

    @staticmethod
    def counts(n: int = 30) -> np.ndarray:
        return np.tile(np.round(coverage.blocks().share * 5e6).astype(np.int32), (n, 1))

    def gaps(self, counts: np.ndarray) -> list[tuple]:
        ids = [f"A{i}" for i in range(len(counts))]
        return list(coverage.Coverage(ids, counts, np.maximum(counts.sum(axis=1), 1), counts.sum(axis=1)).rows())

    def test_a_gap_is_three_blocks_in_a_row_with_almost_nothing(self) -> None:
        at, counts = coverage.blocks(), self.counts()
        block = {(c, s): i for i, (c, s) in enumerate(zip(at.chromosome, at.start.tolist()))}
        for mb in (10, 11, 12):
            counts[0, block["2", mb]] = 3  # of about 2,000
            counts[2, block["2", mb]] //= 8  # over 5%
        counts[1, [block["2", 10], block["2", 11]]] = 0
        # The last two of chromosome 1 and the first two of 2 are not in a row.
        ends = [i for (c, _), i in block.items() if c == "1"][-2:] + [i for (c, _), i in block.items() if c == "2"][:2]
        counts[3, ends] = 0
        found = self.gaps(counts)
        n = len(at.share)
        self.assertEqual(found[0], ("A0", n, 3, 0, [("2", 10, 13)]))
        self.assertEqual([row[1:] for row in found[1:]], [(n, 0, 0, [])] * 29)

    def test_a_block_that_a_whole_store_lacks_is_seen_and_a_sparse_array_is_not_a_gap(self) -> None:
        at, counts = coverage.blocks(), self.counts()
        lost = [i for i, c in enumerate(at.chromosome) if c == "12"]
        counts[:, lost] = 0
        self.assertTrue(all(row[2] > 120 for row in self.gaps(counts)))
        few = np.random.default_rng(1).poisson(at.share * 4000, (1, len(at.share)))  # under two a block
        self.assertEqual(self.gaps(few)[0][2], 0)

    def test_an_array_of_chosen_regions_is_uneven(self) -> None:
        counts = self.counts()
        counts[0] //= 10
        counts[0, ::20] *= 100
        self.assertEqual([row[3] for row in self.gaps(counts)], [1] + [0] * 29)

    def test_a_damaged_file_refuses_the_build(self) -> None:
        self.store()
        self.make()
        path = coverage.path_of(self.root, "OGS-00001")
        path.write_bytes(path.read_bytes()[:200])
        with self.assertRaisesRegex(CatalogError, "not a coverage file"):
            self.build()


class ToleratedLegacyIdTest(TempDirCase):
    """`check()` tolerates ':' in the analysis_id of two legacy releases (#319); the catalog does not."""

    def test_a_store_that_check_passes_only_by_tolerating_319_is_refused_with_that_reason(self) -> None:
        write_bundle(self.registry, "OGS-00002", rows=[analysis_row("probe::liver"), analysis_row("A2")])
        result = self.build()
        self.assertEqual([(d.decision, d.reason) for d in result.decisions], [(
            "refused",
            "the Release Manifest carries analysis_id values containing ':' (1), "
            "tolerated by bundle.check() under #319",
        )])
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analyses"), [(0,)])

    def test_a_clean_legacy_store_is_listed(self) -> None:
        write_bundle(self.registry, "OGS-00002")
        self.assertEqual(self.build().decisions[0].decision, "listed")


class UnrepresentableValuesTest(TempDirCase):
    """A cell the column cannot hold refuses its Store; the build goes on (#323 review)."""

    def refused(self, **cell: str) -> str:
        write_bundle(self.registry, "OGS-00001")
        write_bundle(self.registry, "OGS-00002", rows=[analysis_row("A1", **cell)])
        self.build()
        self.assertEqual(
            query(self.root, "SELECT decision FROM selection WHERE store_id = 'OGS-00001'"),
            [("listed",)],
        )
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analyses WHERE store_id = 'OGS-00002'"), [(0,)])
        (decision, reason), = query(self.root, "SELECT decision, reason FROM selection WHERE store_id = 'OGS-00002'")
        self.assertEqual(decision, "refused")
        return reason

    def test_a_real_that_underflows_to_zero_is_refused(self) -> None:
        self.assertEqual(
            self.refused(original_sd="1e-999"),
            "analyses.tsv row 'A1': original_sd '1e-999' is not representable as a REAL",
        )

    def test_a_real_that_overflows_is_refused(self) -> None:
        self.assertEqual(
            self.refused(original_sd="1e999"),
            "analyses.tsv row 'A1': original_sd '1e999' is not representable as a REAL",
        )

    def test_a_signalling_nan_is_refused_not_raised(self) -> None:
        self.assertEqual(
            self.refused(original_sd="sNaN"),
            "analyses.tsv row 'A1': original_sd 'sNaN' is not a finite number",
        )

    def test_an_integer_beyond_sqlites_64_bits_is_refused(self) -> None:
        self.assertEqual(
            self.refused(trait_bp="9223372036854775808"),
            "analyses.tsv row 'A1': trait_bp '9223372036854775808' is not an integer SQLite can store",
        )

    def test_nan_is_the_absence_marker_of_the_two_threshold_columns(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row("A1", info_score_threshold="NaN", maf_threshold="NaN"),
            analysis_row("A2", info_score_threshold="NaN", maf_threshold="0"),
        ])
        self.build()
        self.assertEqual(
            query(self.root, "SELECT id, info_score_threshold, maf_threshold, typeof(maf_threshold) "
                             "FROM analyses ORDER BY id"),
            [("OGS-00001:A1", None, None, "null"), ("OGS-00001:A2", None, 0.0, "real")],
        )

    def test_nan_in_any_other_numeric_column_is_still_refused(self) -> None:
        self.assertEqual(
            self.refused(original_sd="NaN"),
            "analyses.tsv row 'A1': original_sd 'NaN' is not a finite number",
        )

    def test_zero_is_still_a_value(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1", original_sd="0")])
        self.build()
        self.assertEqual(query(self.root, "SELECT original_sd, typeof(original_sd) FROM analyses"), [(0.0, "real")])


class LabelFallbackTest(TempDirCase):
    def test_label_from_source_records_the_fallback(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row("A1", analysis_label="Curated", source_label="Raw"),
            analysis_row("A2", source_label="Raw"),
            analysis_row("A3"),
        ])
        self.build()
        self.assertEqual(
            query(self.root, "SELECT analysis_id, analysis_label, label_from_source FROM analyses ORDER BY id"),
            [("A1", "Curated", 0), ("A2", "Raw", 1), ("A3", None, 0)],
        )


class EmptyCatalogTest(TempDirCase):
    def test_no_listed_store_gives_a_valid_empty_catalog_and_says_why(self) -> None:
        write_bundle(self.registry, "OGS-00001", status="candidate", validation=False)
        write_bundle(self.registry, "OGS-00002", release={"trial": True})
        self.build()
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analyses"), [(0,)])
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM stores"), [(0,)])
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM selection"), [(2,)])
        report = (self.root / "catalog" / "current" / "report.md").read_text(encoding="utf-8")
        self.assertIn("No Store Release is listed: 2 registered, 0 listed", report)
        self.assertIn("| OGS-00002 | excluded | Trial Store Release |", report)

    def test_an_empty_registry_is_a_valid_empty_catalog(self) -> None:
        self.build()
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM selection"), [(0,)])


class SummaryRenderTest(TempDirCase):
    """The summary report is rendered into the new version before `current` moves (#325).

    The renderer is injected, so these need no Quarto; the real one is exercised by
    `tests/catalog/smoke_summary.py` (`pixi run catalog-summary-smoke`).
    """

    def build_with(self, renderer) -> catalog_build.BuildResult:
        return build_catalog(self.registry, self.root, renderer=renderer)

    def test_a_new_version_has_its_summary_before_current_moves(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        seen = []

        def renderer(version_dir: Path) -> None:
            seen.append((version_dir.name, catalog_publish.current_target(self.root)))
            self.assertTrue((version_dir / "catalog.sqlite").is_file())
            (version_dir / "summary.html").write_text("<html>summary</html>", encoding="utf-8")

        result = self.build_with(renderer)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0][0].endswith(".partial"))
        self.assertIsNone(seen[0][1])
        self.assertEqual((self.root / "catalog" / "current" / "summary.html").read_text(), "<html>summary</html>")
        self.assertEqual(self.current(), f"versions/{result.version}")

    def test_a_failed_render_fails_the_rebuild_and_leaves_current(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        first = self.build_with(lambda d: (d / "summary.html").write_text("first"))
        write_bundle(self.registry, "OGS-00001", rows=[analysis_row("A1"), analysis_row("A3")])

        def failing(version_dir: Path) -> None:
            raise catalog_build.CatalogError("quarto exploded")

        with self.assertRaises(catalog_build.CatalogError):
            self.build_with(failing)
        self.assertEqual(self.current(), f"versions/{first.version}")
        self.assertEqual(self.versions(), [first.version])
        # The next run builds the version afresh rather than trusting a leftover.
        second = self.build_with(lambda d: (d / "summary.html").write_text("second"))
        self.assertNotEqual(second.version, first.version)
        self.assertEqual((self.root / "catalog" / "current" / "summary.html").read_text(), "second")

    def test_the_default_renderer_refuses_before_building_when_the_environment_has_no_quarto(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        with mock.patch.dict(os.environ, {"PATH": ""}):
            os.environ.pop("CONDA_PREFIX", None)
            ensure_licence_tables(self.registry)
            with self.assertRaises(catalog_build.CatalogError) as raised:
                catalog_build.build_catalog(self.registry, self.root)
        self.assertIn("Quarto", str(raised.exception))
        self.assertFalse((self.root / "catalog").exists())

    def test_a_change_to_the_summary_template_gives_a_new_version(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        template = self.tmp / "summary.qmd"
        template.write_text("first template", encoding="utf-8")
        with mock.patch.object(catalog_build.summary, "SOURCE", template):
            first = self.build_with(skip_summary)
            self.assertFalse(self.build_with(skip_summary).published)
            template.write_text("second template", encoding="utf-8")
            second = self.build_with(skip_summary)
        self.assertNotEqual(second.version, first.version)
        self.assertTrue(second.published)

    def test_a_no_op_rebuild_renders_nothing(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        self.build_with(lambda d: (d / "summary.html").write_text("x"))
        calls = []
        again = self.build_with(calls.append)
        self.assertFalse(again.published)
        self.assertEqual(calls, [])


class StoreAssociationDataTest(TempDirCase):
    def test_unreadable_association_payload_does_not_stop_the_build(self) -> None:
        """Only the Store's small analyses.tsv is read, never its association data (#616)."""
        write_bundle(self.registry, "OGS-00001")
        store = paths.store_path("OGS-00001", root=self.root)
        store.mkdir(parents=True)
        data = store / "data"
        data.write_text("x")
        data.chmod(0)
        self.build()
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analyses"), [(2,)])


class ExportsTest(TempDirCase):
    def test_the_tsv_exports_hold_exactly_the_tables_rows(self) -> None:
        write_bundle(self.registry, "OGS-00001", rows=[
            analysis_row("A1", source_label="Height", original_sd="0.5"),
            analysis_row("A2"),
        ])
        write_bundle(self.registry, "OGS-00002", release={"access_posture": "controlled"})
        self.build()
        version = self.root / "catalog" / "current"
        for table, path, order in (
            ("stores", version / "stores.tsv", "store_id"),
            ("analyses", version / "analyses.tsv.gz", "id"),
        ):
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8", newline="") as handle:
                exported = list(csv.reader(handle, delimiter="\t"))
            connection = sqlite3.connect(version / "catalog.sqlite")
            try:
                cursor = connection.execute(f"SELECT * FROM {table} ORDER BY {order}")
                header = [column[0] for column in cursor.description]
                expected = [["" if v is None else str(v) for v in row] for row in cursor.fetchall()]
            finally:
                connection.close()
            self.assertEqual(exported[0], header)
            self.assertEqual(exported[1:], expected)
            self.assertGreater(len(expected), 0)
        self.assertEqual(
            [row[0] for row in exported[1:]],
            ["OGS-00001:A1", "OGS-00001:A2", "OGS-00002:A1", "OGS-00002:A2"],
        )


class RegistryCommitTest(TempDirCase):
    def git(self, *args: str) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}
        return subprocess.run(["git", *args], cwd=self.tmp, env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_a_clean_git_registry_records_its_commit(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        self.git("init", "-q")
        self.git("add", "stores", "resources")
        self.git("commit", "-q", "-m", "registry")
        self.build()
        self.assertEqual(
            query(self.root, "SELECT value FROM catalog_meta WHERE key = 'registry_commit'"),
            [(self.git("rev-parse", "HEAD"),)],
        )

    def test_uncommitted_changes_in_the_registry_refuse_the_build(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        self.git("init", "-q")
        self.git("add", "stores", "resources")
        self.git("commit", "-q", "-m", "registry")
        write_bundle(self.registry, "OGS-00002")
        with self.assertRaisesRegex(catalog_build.CatalogError, "uncommitted changes"):
            self.build()
        self.assertFalse((self.root / "catalog").exists())

    def test_uncommitted_changes_in_the_description_tables_refuse_the_build(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        self.git("init", "-q")
        self.git("add", "stores", "resources")
        self.git("commit", "-q", "-m", "registry")
        folder = descriptions.directory_of_registry(self.registry)
        folder.mkdir(parents=True)
        (folder / descriptions.LABELS_FILE).write_text("\t".join(descriptions.LABELS_COLUMNS) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(catalog_build.CatalogError, "uncommitted changes(.|\n)*descriptions"):
            self.build()

    def test_uncommitted_changes_in_the_year_tables_refuse_the_build(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        self.git("init", "-q")
        self.git("add", "stores", "resources")
        self.git("commit", "-q", "-m", "registry")
        folder = years.directory_of_registry(self.registry)
        folder.mkdir(parents=True)
        (folder / years.STUDIES_FILE).write_text("\t".join(years.STUDIES_COLUMNS) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(catalog_build.CatalogError, "uncommitted changes(.|\n)*years"):
            self.build()

    def test_uncommitted_changes_in_the_ancestry_estimates_refuse_the_build(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        self.git("init", "-q")
        self.git("add", "stores", "resources")
        self.git("commit", "-q", "-m", "registry")
        folder = ancestry_estimates.directory_of_registry(self.registry)
        folder.mkdir(parents=True)
        (folder / ancestry_estimates.ESTIMATES_FILE).write_text(
            "\t".join(ancestry_estimates.ESTIMATES_COLUMNS) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(catalog_build.CatalogError, "uncommitted changes(.|\n)*ancestry"):
            self.build()

    def test_uncommitted_changes_in_the_licence_tables_refuse_the_build(self) -> None:
        """The Catalog is built from the licence tables too, so the commit must describe them (#647)."""
        write_bundle(self.registry, "OGS-00001")
        folder = licences.directory_of_registry(self.registry)
        shutil.copyfile(licences.directory(paths.REPO_ROOT) / licences.TERMS_FILE, folder / licences.TERMS_FILE)
        self.git("init", "-q")
        self.git("add", "stores", "resources")
        self.git("commit", "-q", "-m", "registry")
        (folder / licences.TERMS_FILE).write_text(
            (folder / licences.TERMS_FILE).read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(catalog_build.CatalogError, "uncommitted changes(.|\n)*terms.tsv"):
            self.build()
        self.assertFalse((self.root / "catalog").exists())


class FeaturesTest(unittest.TestCase):
    """Retired Stores, search, counts, types and indexes (#324), on one built catalog."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="analysis_catalog_features_"))
        registry, cls.root = cls.tmp / "stores", cls.tmp / "root"
        registry.mkdir()
        cls.root.mkdir()
        write_bundle(registry, "OGS-00001", release={"association_coverage": "gwas"}, rows=[
            analysis_row("L1", analysis_label="Standing height", trait_ontology_label="body height",
                         consortium="GIANT", first_author="Yengo", sample_size="5000"),
            analysis_row("L2", analysis_label="Asthma", assigned_ancestry="EAS",
                         stored_effect_scale="log_or", sample_size_kind="case_control",
                         n_cases="10", n_controls="90"),
            analysis_row("L3", analysis_label="Weight", assigned_ancestry="", sample_size="300"),
            analysis_row("L4", analysis_label="Sitting", stored_effect_scale="sd", sample_size_kind="case_control"),
            analysis_row("L5", analysis_label="Odd", stored_effect_scale="", sample_size_kind="total"),
            analysis_row("L6", analysis_label="Hazard", stored_effect_scale="log_hazard",
                         sample_size_kind="case_control", n_cases="5", n_controls="50"),
            analysis_row("L8", analysis_label="Meta", assigned_ancestry="", source_ancestry_label="META"),
            analysis_row("L9", analysis_label="Other label", assigned_ancestry="",
                         source_ancestry_label="European"),
            analysis_row("L10", analysis_label="Effective", sample_size_kind="effective"),
            analysis_row("L11", analysis_label="Assigned wins", assigned_ancestry="EAS",
                         source_ancestry_label="META"),
        ])
        write_bundle(registry, "OGS-00002", layout="ragged",
                     release={"access_posture": "controlled",
                              "association_coverage": "cis_and_signals"}, rows=[
            analysis_row("E1", analysis_label="BRCA2 expression", tissue="liver", trait_chr="13",
                         trait_bp="32000000", assigned_ancestry="AFR"),
            analysis_row("E2", analysis_label="BRCA2 protein", context="SomaScan", trait_chr="13",
                         trait_bp="32100000"),
            analysis_row("E3", analysis_label="Metabolite", trait_chr="1", trait_bp="5"),
            analysis_row("E4", analysis_label="Blank context", context=" ", tissue=""),
        ])
        write_bundle(registry, "OGS-00003", status="superseded",
                     release={"superseded_by": "OGS-00001"}, rows=[
            analysis_row("S1", analysis_label="Old height", consortium="GIANT"),
            analysis_row("S2", analysis_label="Old hidden", exclude_from_build="true"),
        ])
        write_bundle(registry, "OGS-00004", status="withdrawn", rows=[
            analysis_row("W1", analysis_label="Withdrawn thing", first_author="Gone"),
        ])
        write_bundle(registry, "OGS-00005", status="superseded", release={"trial": True, "superseded_by": "OGS-00001"},
                     rows=[analysis_row("T1")])
        write_bundle(registry, "OGS-00006", status="withdrawn", n_analyses=9)
        build_catalog(registry, cls.root)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # placeholder rows

    def test_a_superseded_stores_analyses_resolve_with_their_successor(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT a.id, a.status, s.superseded_by, a.listed FROM analyses a "
                             "JOIN stores s USING (store_id) WHERE a.id = 'OGS-00003:S1'"),
            [("OGS-00003:S1", "superseded", "OGS-00001", 0)],
        )
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analyses WHERE store_id = 'OGS-00003'"), [(1,)])

    def test_a_withdrawn_stores_analyses_resolve_without_a_successor(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT a.status, s.superseded_by, a.listed FROM analyses a "
                             "JOIN stores s USING (store_id) WHERE a.id = 'OGS-00004:W1'"),
            [("withdrawn", None, 0)],
        )

    def test_a_retired_trial_store_and_a_failed_placeholder_are_not_resolvable(self) -> None:
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analyses WHERE store_id IN ('OGS-00005', 'OGS-00006')"),
                         [(0,)])
        self.assertEqual(
            query(self.root, "SELECT decision FROM selection WHERE store_id IN ('OGS-00005', 'OGS-00006') "
                             "ORDER BY store_id"),
            [("excluded",), ("refused",)],
        )

    def test_a_retired_store_is_not_listed_searchable_or_counted(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT COUNT(*) FROM listed_analyses WHERE store_id IN ('OGS-00003', 'OGS-00004')"),
            [(0,)],
        )
        for term in ("Old", "Withdrawn", "Gone"):
            self.assertEqual(
                query(self.root, "SELECT COUNT(*) FROM analysis_search WHERE analysis_search MATCH ?", term),
                [(0,)],
            )
        self.assertEqual(
            query(self.root, "SELECT COUNT(*) FROM counts WHERE dimension = 'store' "
                             "AND value IN ('OGS-00003', 'OGS-00004')"),
            [(0,)],
        )

    # search

    def test_search_finds_an_analysis_by_each_of_the_four_fields(self) -> None:
        for term, expected in (
            ("Standing", "OGS-00001:L1"),
            ("body", "OGS-00001:L1"),
            ("Yengo", "OGS-00001:L1"),
            ("expression", "OGS-00002:E1"),
        ):
            with self.subTest(term=term):
                self.assertEqual(
                    query(self.root, "SELECT a.id FROM analysis_search s JOIN analyses a ON a.rowid = s.rowid "
                                     "WHERE analysis_search MATCH ?", term),
                    [(expected,)],
                )
        self.assertEqual(
            query(self.root, "SELECT a.id FROM analysis_search s JOIN analyses a ON a.rowid = s.rowid "
                             "WHERE analysis_search MATCH 'consortium:GIANT'"),
            [("OGS-00001:L1",)],
        )

    # counts

    def test_every_count_table_agrees_with_a_group_by_over_listed_analyses(self) -> None:
        dimensions = {
            "store": "a.store_id",
            "ancestry": "a.ancestry_category",
            "tissue": "a.tissue",
            "effect_scale": "a.stored_effect_scale",
            "outcome_type": "a.outcome_type",
            "trait_class": "a.trait_class",
            "coverage": "s.association_coverage",
        }
        for dimension, expression in dimensions.items():
            with self.subTest(dimension=dimension):
                expected = query(
                    self.root,
                    f"SELECT {expression}, COUNT(*) FROM analyses a JOIN stores s USING (store_id) "
                    "WHERE a.status = 'validated' GROUP BY 1 ORDER BY 1",
                )
                got = query(self.root, "SELECT value, n_analyses FROM counts WHERE dimension = ? ORDER BY value",
                            dimension)
                self.assertEqual(got, expected)
                self.assertEqual(sum(n for _, n in got), 14)

    def test_null_is_a_category_of_its_own(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT value, n_analyses FROM counts WHERE dimension = 'ancestry' ORDER BY value"),
            [(None, 2), ("AFR", 1), ("EAS", 2), ("EUR", 8), ("META", 1)],
        )

    def test_meta_is_counted_as_meta_not_unassigned(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT id, ancestry_category FROM analyses WHERE id IN "
                             "('OGS-00001:L8', 'OGS-00001:L9', 'OGS-00001:L11', 'OGS-00001:L3') ORDER BY id"),
            [("OGS-00001:L11", "EAS"), ("OGS-00001:L3", None), ("OGS-00001:L8", "META"), ("OGS-00001:L9", None)],
        )

    # types

    def test_the_analysis_type_columns(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT id, outcome_type, trait_class FROM analyses WHERE store_id IN "
                             "('OGS-00001', 'OGS-00002') ORDER BY store_id, length(analysis_id), analysis_id"),
            [
                ("OGS-00001:L1", "continuous", "phenotype"),
                ("OGS-00001:L2", "binary", "phenotype"),
                ("OGS-00001:L3", "continuous", "phenotype"),
                ("OGS-00001:L4", "binary", "phenotype"),
                ("OGS-00001:L5", None, "phenotype"),
                ("OGS-00001:L6", "binary", "phenotype"),
                ("OGS-00001:L8", "continuous", "phenotype"),
                ("OGS-00001:L9", "continuous", "phenotype"),
                ("OGS-00001:L10", "continuous", "phenotype"),
                ("OGS-00001:L11", "continuous", "phenotype"),
                ("OGS-00002:E1", "continuous", "molecular"),
                ("OGS-00002:E2", "continuous", "molecular"),
                ("OGS-00002:E3", "continuous", "molecular"),
                ("OGS-00002:E4", "continuous", "phenotype"),
            ],
        )

    # indexes

    def plan(self, sql: str, *args: Any) -> str:
        return query_plan(self.root, sql, *args)

    def test_sorting_and_keyset_paging_use_an_index_on_every_sortable_column(self) -> None:
        for column in SORTABLE_COLUMNS:
            with self.subTest(column=column):
                if column == "id":
                    sort = self.plan("SELECT id FROM listed_analyses ORDER BY id LIMIT 10")
                    keyset = self.plan("SELECT id FROM listed_analyses WHERE id > ? ORDER BY id LIMIT 10", "x")
                else:
                    sort = self.plan(f"SELECT id FROM listed_analyses ORDER BY {column}, id LIMIT 10")
                    keyset = self.plan(
                        f"SELECT id FROM listed_analyses WHERE ({column}, id) > (?, ?) "
                        f"ORDER BY {column}, id LIMIT 10", "x", "y",
                    )
                for plan in (sort, keyset):
                    self.assertRegex(plan, r"USING (COVERING )?INDEX")
                    self.assertNotIn("TEMP B-TREE", plan)
                self.assertIn("SEARCH", keyset)

    def test_filtering_on_the_derived_columns_searches_an_index(self) -> None:
        for column in ("ancestry_category", "outcome_type", "trait_class", "assigned_ancestry"):
            with self.subTest(column=column):
                plan = self.plan(f"SELECT id FROM listed_analyses WHERE {column} = ? ORDER BY id LIMIT 10", "x")
                self.assertRegex(plan, rf"SEARCH analyses USING (COVERING )?INDEX analyses_by_{column} ")
                self.assertNotIn("TEMP B-TREE", plan)

    def test_a_region_lookup_uses_the_chromosome_and_position_index(self) -> None:
        plan = self.plan("SELECT id FROM listed_analyses WHERE trait_chr = ? AND trait_bp BETWEEN ? AND ?",
                         "13", 1, 2)
        self.assertRegex(plan, r"SEARCH analyses USING (COVERING )?INDEX")
        self.assertIn("trait_bp>", plan)

    def test_a_lookup_by_id_uses_the_primary_key(self) -> None:
        self.assertRegex(self.plan("SELECT * FROM analyses WHERE id = ?", "OGS-00003:S1"),
                         r"SEARCH analyses USING INDEX sqlite_autoindex")


class SearchIntegrityTest(unittest.TestCase):
    """The full-text index covers listed rows only, with placeholders interleaved before and between them."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="analysis_catalog_search_"))
        registry, cls.root = cls.tmp / "stores", cls.tmp / "root"
        registry.mkdir()
        cls.root.mkdir()
        write_bundle(registry, "OGS-00001", status="withdrawn",
                     rows=[analysis_row("W1", analysis_label="Gone alpha"), analysis_row("W2", analysis_label="Gone beta")])
        write_bundle(registry, "OGS-00002", rows=[analysis_row("A1", analysis_label="Kept alpha")])
        write_bundle(registry, "OGS-00003", status="superseded", release={"superseded_by": "OGS-00004"},
                     rows=[analysis_row("S1", analysis_label="Old alpha")])
        write_bundle(registry, "OGS-00004", rows=[analysis_row("B1", analysis_label="Kept beta")])
        build_catalog(registry, cls.root)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_the_integrity_check_passes(self) -> None:
        query(self.root, "INSERT INTO analysis_search(analysis_search, rank) VALUES('integrity-check', 1)")

    def test_search_returns_only_listed_rows_with_their_own_text(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT a.id, s.analysis_label FROM analysis_search s JOIN analyses a ON a.rowid = s.rowid "
                             "WHERE analysis_search MATCH 'alpha OR beta' ORDER BY a.id"),
            [("OGS-00002:A1", "Kept alpha"), ("OGS-00004:B1", "Kept beta")],
        )

    def test_a_scan_of_the_index_holds_no_placeholder(self) -> None:
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM analysis_search"), [(2,)])


class BrowsingTest(unittest.TestCase):
    """Built for reading over HTTP range requests, as opengwas.io's Data page does (#452)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="analysis_catalog_browsing_"))
        registry, cls.root = cls.tmp / "stores", cls.tmp / "root"
        registry.mkdir()
        cls.root.mkdir()
        write_bundle(registry, "OGS-00001", rows=[
            analysis_row("ukb-b-10001", analysis_label="Diastolic blood pressure", sample_size="400000"),
            analysis_row("ukb-b-10002", analysis_label="Systolic blood pressure", sample_size="380000"),
        ])
        write_bundle(registry, "OGS-00002", rows=[
            analysis_row("GCST90476024", analysis_label="Asthma", source_analysis_id="GCST90476024"),
            analysis_row("A2", analysis_label="Height", source_analysis_id="finngen-R13-HEIGHT"),
        ])
        write_bundle(registry, "OGS-00003", status="withdrawn", rows=[
            analysis_row("ukb-b-99999", analysis_label="Gone", source_analysis_id="GCST00000001"),
        ])
        # Enough distinct words that FTS5's `rebuild` writes its index as several segments.
        words = random.Random(452)
        write_bundle(registry, "OGS-00004", rows=[
            analysis_row(f"W{i}", analysis_label=" ".join(
                "".join(words.choices("abcdefghijklmnop", k=8)) for _ in range(40)))
            for i in range(600)
        ])
        build_catalog(registry, cls.root)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def search(self, match: str) -> list[str]:
        return [row[0] for row in query(
            self.root, "SELECT a.id FROM analysis_search s JOIN analyses a ON a.rowid = s.rowid "
                       "WHERE analysis_search MATCH ? ORDER BY a.id", match)]

    def test_search_finds_an_analysis_by_its_own_and_its_sources_id(self) -> None:
        for match, expected in (
            ('"ukb-b-10001"', ["OGS-00001:ukb-b-10001"]),
            ("GCST90476024", ["OGS-00002:GCST90476024"]),
            ('"finngen-R13-HEIGHT"', ["OGS-00002:A2"]),
            ("analysis_id:A2", ["OGS-00002:A2"]),
        ):
            with self.subTest(match=match):
                self.assertEqual(self.search(match), expected)

    def test_a_placeholder_rows_ids_are_not_searchable(self) -> None:
        self.assertEqual(query(self.root, "SELECT listed FROM analyses WHERE id = 'OGS-00003:ukb-b-99999'"), [(0,)])
        self.assertEqual(self.search('"ukb-b-99999"'), [])
        self.assertEqual(self.search("GCST00000001"), [])

    def test_pages_are_32_kb_so_each_range_request_reads_more(self) -> None:
        self.assertEqual(query(self.root, "PRAGMA page_size"), [(32768,)])

    def test_the_data_pages_default_listings_read_only_a_covering_index(self) -> None:
        # The columns of the Data page's results table, in opengwasdb-website's `catalogue-search.js`.
        columns = "id, store_id, analysis_label, ancestry_category, sample_size, trait_class, outcome_type, tissue"
        for order, index in (
            ("analysis_label, id", "analyses_browse_by_label"),
            ("sample_size DESC, id DESC", "analyses_browse_by_sample_size"),
        ):
            with self.subTest(order=order):
                # The page's second page: 25 results a page, and one more to know there is a next.
                plan = query_plan(self.root, f"SELECT {columns} FROM listed_analyses "
                                             f"ORDER BY {order} LIMIT 26 OFFSET 25")
                self.assertEqual(plan, f"SCAN analyses USING COVERING INDEX {index}")

    def search_blocks(self, *commands: str) -> tuple[list[tuple], list[tuple]]:
        """The search index's blocks before and after running FTS5 `commands`, on a copy."""
        copy = self.tmp / "search-commands.sqlite"
        shutil.copyfile(self.root / "catalog" / "current" / "catalog.sqlite", copy)
        connection = sqlite3.connect(copy)
        try:
            blocks = "SELECT id, block FROM analysis_search_data ORDER BY id"
            before = connection.execute(blocks).fetchall()
            for command in commands:
                connection.execute("INSERT INTO analysis_search(analysis_search) VALUES(?)", (command,))
            connection.commit()
            return before, connection.execute(blocks).fetchall()
        finally:
            connection.close()

    def test_the_fixture_has_enough_text_for_a_rebuild_to_need_optimising(self) -> None:
        rebuilt, optimised = self.search_blocks("rebuild")[1], self.search_blocks("rebuild", "optimize")[1]
        # Not assertNotEqual: a diff of the index's blocks takes minutes to print.
        self.assertTrue(rebuilt != optimised, f"optimize left a fresh rebuild's {len(rebuilt)} blocks as they were")

    def test_the_search_index_is_already_optimised(self) -> None:
        # FTS5 `optimize` merges the index into one segment; on one already merged it changes nothing.
        before, after = self.search_blocks("optimize")
        self.assertTrue(after == before, f"optimize rewrote the index: {len(before)} blocks became {len(after)}")

    def test_the_file_holds_no_free_pages_for_a_reader_to_fetch(self) -> None:
        self.assertEqual(query(self.root, "PRAGMA freelist_count"), [(0,)])

    def test_vacuuming_keeps_the_search_index_joined_to_its_rows(self) -> None:
        # VACUUM may renumber rowids, and the search index finds its rows by rowid.
        self.assertEqual(query(self.root, "PRAGMA integrity_check"), [("ok",)])
        query(self.root, "INSERT INTO analysis_search(analysis_search, rank) VALUES('integrity-check', 1)")


class OutcomeTypeTest(unittest.TestCase):
    """An SD effect is continuous whatever its sample size's granularity (#362)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="analysis_catalog_outcome_type_"))
        registry, cls.root = cls.tmp / "stores", cls.tmp / "root"
        registry.mkdir()
        cls.root.mkdir()
        write_bundle(registry, "OGS-00001", rows=[
            analysis_row("V1", stored_effect_scale="sd", sample_size_kind="variant_level"),
            analysis_row("T1", stored_effect_scale="sd", sample_size_kind="total"),
            analysis_row("C1", stored_effect_scale="sd", sample_size_kind="case_control",
                         n_cases="10", n_controls="90"),
            analysis_row("B1", stored_effect_scale="log_or", sample_size_kind="case_control",
                         n_cases="10", n_controls="90"),
            analysis_row("N1", stored_effect_scale="", sample_size_kind=""),
            # Divided by the SD its own SEs imply, and linear on 0/1, by recorded corrections (#643); E1's cells
            # read as D1's, but no correction records it, so nothing is said of its SD.
            analysis_row("D1", stored_effect_scale="sd", sample_size_kind="total"),
            analysis_row("L1", stored_effect_scale="log_or", sample_size_kind="case_control",
                         n_cases="10", n_controls="90"),
            analysis_row("E1", stored_effect_scale="sd", sample_size_kind="total"),
            # Read from a copy z_to_beta repaired, by the bundle's record of its repaired copies (#643).
            analysis_row("Z1", stored_effect_scale="sd", sample_size_kind="total"),
        ])
        with (registry / "OGS-00001" / "analyses.tsv").open(newline="", encoding="utf-8") as handle:
            checksum = next(r["checksum"] for r in csv.DictReader(handle, delimiter="\t") if r["analysis_id"] == "Z1")
        (registry / "OGS-00001" / "sidecars").mkdir(exist_ok=True)
        (registry / "OGS-00001" / "sidecars" / "source_repairs.tsv").write_text(
            "analysis_id\trepair\tfault\toriginal_sha256\tsha256\tparameters\n"
            f"Z1\tz_to_beta\teffect_is_a_z_score\t{'0' * 64}\t{checksum}\t\n", encoding="utf-8")
        validation = registry / "OGS-00001" / "validation.yaml"
        record = yaml.safe_load(validation.read_text(encoding="utf-8"))
        record["effect_scale_corrections"] = [
            {"release_id": "R2", "rescaled": [{"analysis_id": "D1", "basis": "undo_sd", "factor": 2.0}]},
            {"release_id": "R3", "rescaled": [
                {"analysis_id": "D1", "basis": "divide_sd", "factor": 2.5, "source_unit": "cups per day",
                 "to": {"stored_effect_scale": "sd", "original_sd_method": "estimated_from_source_maf"}},
                {"analysis_id": "L1", "basis": "linear_0_1", "factor": 70.5}]},
            # A corrected sample size says nothing of the scale: D1's note stands (#643).
            {"release_id": "R4", "rescaled": [{"analysis_id": "D1", "basis": "sample_size_only", "factor": 1.0}]},
            # Nor does saying what its effect is (ADR 0047).
            {"release_id": "R5", "rescaled": [{"analysis_id": "D1", "basis": "labels_only", "factor": 1.0}]},
        ]
        validation.write_text(yaml.safe_dump(record), encoding="utf-8")
        build_catalog(registry, cls.root)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_the_outcome_type_of_each_literal_pair(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT id, outcome_type FROM analyses ORDER BY id"),
            [
                ("OGS-00001:B1", "binary"),
                ("OGS-00001:C1", "binary"),
                ("OGS-00001:D1", "continuous"),
                ("OGS-00001:E1", "continuous"),
                ("OGS-00001:L1", "binary"),
                ("OGS-00001:N1", None),
                ("OGS-00001:T1", "continuous"),
                ("OGS-00001:V1", "continuous"),
                ("OGS-00001:Z1", "continuous"),
            ],
        )

    def test_the_outcome_type_count_agrees(self) -> None:
        self.assertEqual(
            query(self.root, "SELECT value, n_analyses FROM counts WHERE dimension = 'outcome_type' "
                             "ORDER BY value"),
            [(None, 1), ("binary", 3), ("continuous", 5)],
        )

    def test_a_divide_sd_row_and_a_z_to_beta_row_say_how_their_sd_was_estimated(self) -> None:
        # From the recorded correction, the latest for each Analysis, or the repair record, never from the cells alone.
        self.assertEqual(
            query(self.root, "SELECT id, effect_scale_note FROM listed_analyses WHERE effect_scale_note IS NOT NULL"),
            [("OGS-00001:D1", "per SD, estimated from the study's SEs"),
             ("OGS-00001:Z1", "per SD, estimated from Z-scores")],
        )


SORTABLE_COLUMNS = (
    "id", "store_id", "analysis_label", "trait_ontology_label", "assigned_ancestry", "tissue",
    "stored_effect_scale", "sample_size", "ancestry_category", "outcome_type", "trait_class",
)


class LdResourcesTest(TempDirCase):
    """The `ld_resources` table: the LD Store Registry's records, typed (#537, ADR 0042)."""

    RECORD = paths.REPO_ROOT / "tests" / "ld-registry" / "fixtures" / "record-ogl-00001.yaml"

    @classmethod
    def setUpClass(cls) -> None:
        """One build of OGL-00001, a listed panel and an unlisted one, for the tests that only read the table.

        The listed panel is the calibration control with its `ld.bytes` taken out, so one count is unknown. A
        CPRA-native panel would need its source records too (`ld_registry.panels.lineage_errors`)."""
        cls.tmp_shared = Path(tempfile.mkdtemp(prefix="analysis_catalog_ld_"))
        registry = cls.tmp_shared / "stores"
        document = yaml.safe_load(cls.RECORD.read_text(encoding="utf-8"))
        (registry / "ld" / "OGL-00001").mkdir(parents=True)
        (registry / "ld" / "OGL-00001" / "record.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        source = paths.REPO_ROOT / "resources" / "reference-resources"
        for resource_id in ("hgdp1kgp-hg38-eur-calibration", "ukb-hg38-eur-ld"):
            shutil.copytree(source / resource_id, cls.tmp_shared / "resources" / "reference-resources" / resource_id)
        calibration = cls.tmp_shared / "resources" / "reference-resources" / "hgdp1kgp-hg38-eur-calibration" / "resource.yaml"
        declared = yaml.safe_load(calibration.read_text(encoding="utf-8"))
        del declared["ld"]["bytes"]
        calibration.write_text(yaml.safe_dump(declared, sort_keys=False), encoding="utf-8")
        cls.shared_root = cls.tmp_shared / "artifact-root"
        cls.shared_root.mkdir()
        build_catalog(registry, cls.shared_root)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp_shared, ignore_errors=True)

    def shared(self, sql: str) -> list[tuple]:
        return query(self.shared_root, sql)

    def shared_row(self) -> dict[str, Any]:
        connection = sqlite3.connect(self.shared_root / "catalog" / "current" / "catalog.sqlite")
        connection.row_factory = sqlite3.Row
        try:
            return dict(connection.execute("SELECT * FROM ld_resources WHERE ld_id = 'OGL-00001'").fetchone())
        finally:
            connection.close()

    def put_record(self, ld_id: str = "OGL-00001", **changes: Any) -> Path:
        document = yaml.safe_load(self.RECORD.read_text(encoding="utf-8"))
        document.update(changes)
        document["ld_id"] = ld_id
        path = self.registry / "ld" / ld_id / "record.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        return path

    def row(self, ld_id: str = "OGL-00001") -> dict[str, Any]:
        connection = sqlite3.connect(self.root / "catalog" / "current" / "catalog.sqlite")
        connection.row_factory = sqlite3.Row
        try:
            return dict(connection.execute("SELECT * FROM ld_resources WHERE ld_id = ?", (ld_id,)).fetchone())
        finally:
            connection.close()

    def test_the_table_mirrors_the_registrys_columns_in_order(self) -> None:
        from ld_registry import rows as ld_rows

        names = [r[1] for r in self.shared("PRAGMA table_info(ld_resources)")]
        self.assertEqual(names, list(ld_rows.COLUMNS))
        self.assertEqual(names[-2:], ["default", "access_posture"])

    def test_values_are_typed_and_a_missing_value_is_null(self) -> None:
        row = self.shared_row()
        self.assertEqual(
            (row["ld_id"], row["label"], row["n"], row["k"], row["n_variants"], row["t_far"], row["status"]),
            ("OGL-00001", "hgdp1kgp-v2-EUR-k10", 665, 10, 8586889, 0.03186544342507645, "served"),
        )
        self.assertEqual(row["store_bytes"], 79279262640)
        self.assertEqual(row["build_wall_s"], 2029)
        self.assertEqual(row["access_posture"], "public")
        for missing in ("t_partner", "n_blocks", "genotype_bytes", "default"):
            self.assertIsNone(row[missing], missing)
        types = {
            name: self.shared(f"SELECT typeof({name}) FROM ld_resources")[0][0]
            for name in ("n", "k", "n_variants", "store_bytes", "build_wall_s", "r_scale", "t_far", "t_partner", "label")
        }
        self.assertEqual(types, {
            "n": "integer", "k": "integer", "n_variants": "integer", "store_bytes": "integer",
            "build_wall_s": "integer", "r_scale": "integer", "t_far": "real", "t_partner": "null", "label": "text",
        })

    def put_panels(self, *resource_ids: str) -> Path:
        """Copy the committed `ld_panel` declarations into the registry's repository."""
        source = paths.REPO_ROOT / "resources" / "reference-resources"
        target = self.tmp / "resources" / "reference-resources"
        for resource_id in resource_ids:
            shutil.copytree(source / resource_id, target / resource_id)
        return target / resource_ids[0] / "resource.yaml"

    def test_a_panel_is_a_row_with_typed_counts_and_null_for_unknown_ones(self) -> None:
        connection = sqlite3.connect(self.shared_root / "catalog" / "current" / "catalog.sqlite")
        connection.row_factory = sqlite3.Row
        try:
            rows = {r["ld_id"]: dict(r) for r in connection.execute("SELECT * FROM ld_resources WHERE kind = 'ld_panel'")}
        finally:
            connection.close()
        # The unlisted sorted-form panel (ukb-hg38-eur-ld, #576) gives no row.
        self.assertEqual(sorted(rows), ["OGL-00012"])
        eur = rows["OGL-00012"]
        self.assertEqual((eur["ancestry"], eur["n"], eur["n_variants"], eur["n_blocks"], eur["access_posture"]),
                         ("EUR", 771, 9783946, 1357, "public"))
        self.assertIsNone(eur["store_bytes"], "a count the declaration does not hold")
        self.assertEqual(
            self.shared("SELECT typeof(n_variants), typeof(n_blocks), typeof(store_bytes) FROM ld_resources WHERE ld_id = 'OGL-00012'"),
            [("integer", "integer", "null")],
        )

    def test_the_table_has_the_rows_the_index_writes(self) -> None:
        from ld_registry import index as ld_index

        ld_index.generate_ld_index(
            self.tmp_shared / "stores" / "ld", self.tmp_shared, self.tmp_shared / "resources" / "reference-resources"
        )
        with open(self.tmp_shared / "ld-resources.tsv", encoding="utf-8", newline="") as handle:
            tsv_ids = [r["ld_id"] for r in csv.DictReader(handle, delimiter="\t")]
        self.assertEqual([r[0] for r in self.shared("SELECT ld_id FROM ld_resources ORDER BY ld_id")], tsv_ids)
        self.assertEqual(len(tsv_ids), 2)

    def test_a_panel_declaration_change_gives_a_new_version(self) -> None:
        declaration = self.put_panels("hgdp1kgp-hg38-eur-calibration")
        first = catalog_publish.compute_version(self.registry, [])
        declaration.write_text(declaration.read_text(encoding="utf-8") + "\n# a change\n", encoding="utf-8")
        self.assertNotEqual(catalog_publish.compute_version(self.registry, []), first)

    def test_a_declaration_that_is_not_a_panel_is_not_hashed(self) -> None:
        self.put_panels("hgdp1kgp-hg38-eur-calibration")
        other = self.tmp / "resources" / "reference-resources" / "other" / "resource.yaml"
        other.parent.mkdir()
        other.write_text("kind: something_else\n", encoding="utf-8")
        first = catalog_publish.compute_version(self.registry, [])
        other.write_text("kind: something_else\nnote: changed\n", encoding="utf-8")
        self.assertEqual(catalog_publish.compute_version(self.registry, []), first)

    def test_a_panel_declaration_error_refuses_the_build(self) -> None:
        declaration = self.put_panels("hgdp1kgp-hg38-eur-calibration")
        declaration.write_text(declaration.read_text(encoding="utf-8").replace("ld_ids", "ld_idz"), encoding="utf-8")
        with self.assertRaises(CatalogError):
            self.build()

    def test_a_declared_default_is_one(self) -> None:
        self.put_record(default=True)
        self.put_record("OGL-00002", status="reference")
        self.build()
        self.assertEqual(self.row()["default"], 1)
        self.assertIsNone(self.row("OGL-00002")["default"])

    def test_a_registry_without_records_has_an_empty_table(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        self.build()
        self.assertEqual(query(self.root, "SELECT COUNT(*) FROM ld_resources"), [(0,)])

    def test_a_record_error_refuses_the_build_naming_the_record(self) -> None:
        path = self.put_record(status="live")
        with self.assertRaises(CatalogError) as caught:
            self.build()
        self.assertIn(str(path), str(caught.exception))
        self.assertIn("status", str(caught.exception))
        self.assertFalse((self.root / "catalog" / "versions").exists() and self.versions())
        self.assertIsNone(catalog_publish.current_target(self.root))

    def test_two_defaults_for_one_ancestry_refuse_the_build(self) -> None:
        self.put_record(default=True)
        second = self.put_record("OGL-00002", default=True)
        with self.assertRaises(CatalogError) as caught:
            self.build()
        self.assertIn(str(second), str(caught.exception))

    def test_a_record_change_gives_a_new_version(self) -> None:
        path = self.put_record()
        first = catalog_publish.compute_version(self.registry, [])
        path.write_text(path.read_text(encoding="utf-8").replace("licence: to confirm", "licence: CC-BY-4.0"), encoding="utf-8")
        self.assertNotEqual(catalog_publish.compute_version(self.registry, []), first)

    def test_a_change_to_the_ld_registry_source_gives_a_new_version(self) -> None:
        import ld_registry

        copy = self.tmp / "ld_registry"
        shutil.copytree(Path(ld_registry.__file__).parent, copy, ignore=shutil.ignore_patterns("__pycache__"))
        self.put_record()
        with mock.patch.object(catalog_publish, "LD_REGISTRY_DIR", copy):
            first = catalog_publish.compute_version(self.registry, [])
            with open(copy / "rows.py", "a", encoding="utf-8") as handle:
                handle.write("\n# a change to a column\n")
            second = catalog_publish.compute_version(self.registry, [])
        self.assertNotEqual(second, first)

    def test_the_table_is_laid_out_for_range_reads(self) -> None:
        """ADR 0041: rows are clustered by id in the table's own b-tree, with no separate key index."""
        (sql,) = self.shared("SELECT sql FROM sqlite_master WHERE name = 'ld_resources'")[0]
        self.assertIn("WITHOUT ROWID", sql)
        self.assertEqual(self.shared("PRAGMA page_size"), [(32768,)])

    def test_the_stores_files_are_hashed_under_their_own_labels(self) -> None:
        """The Stores' hashing is unchanged by the shared tree walk: `<store_id>/<relative path>`."""
        write_bundle(self.registry, "OGS-00001")
        labels: list[str] = []
        real = catalog_publish._feed_file
        with mock.patch.object(catalog_publish, "_feed_file", lambda d, label, path: (labels.append(label), real(d, label, path))):
            catalog_publish.compute_version(self.registry, ["OGS-00001"])
        self.assertEqual(
            [l for l in labels if l.startswith("OGS-00001/")],
            sorted(f"OGS-00001/{p.name}" for p in (self.registry / "OGS-00001").iterdir()),
        )
        self.assertFalse([l for l in labels if l.startswith("ld/")])

    def test_a_registry_without_ld_has_the_version_of_an_empty_ld_directory(self) -> None:
        write_bundle(self.registry, "OGS-00001")
        bare = catalog_publish.compute_version(self.registry, ["OGS-00001"])
        (self.registry / "ld").mkdir()
        self.assertEqual(catalog_publish.compute_version(self.registry, ["OGS-00001"]), bare)


class RunbookInstructionTest(unittest.TestCase):
    """The catalog's own instruction sends the operator to `main`, where work lands (#386).

    Every merge to `main` is a version, and `docs/spec/analysis-catalog.md` says
    to run the catalog there from a clean checkout of `origin/main`; a module
    docstring still saying `dev` contradicts the runbook it is part of.
    """

    def test_the_module_documentation_names_main(self) -> None:
        from analysis_catalog import __main__ as catalog_main

        documentation = catalog_main.__doc__ or ""
        self.assertIn("after a merge to `main`", documentation)
        self.assertNotIn("`dev`", documentation)


if __name__ == "__main__":
    unittest.main()
