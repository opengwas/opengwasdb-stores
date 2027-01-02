#!/usr/bin/env python3
"""A shared Hybrid's Increment takes Analyses from several Source Collections (ADR 0046 §1, §2, §6).

- ``shared_hybrid: true`` in a release config declares a Hybrid shared; every other Store
  keeps the one-source rule, and ``--collection-config`` on its Increment is refused.
- Each ``--collection-config`` names another Source Collection, with its own frozen
  inventory, Column Map, defaults and reviewed tables, and shares every other setting with
  the bundle's config. A difference is refused, naming the setting.
- Each collection is resolved into its own Resolution Area under its own config, and the
  rows of all of them are one Increment Bundle: ``source_snapshot.sources`` lists each
  collection with its snapshot, and ``sidecars/source_collections.tsv`` names each row's.
- A collection whose redistribution terms are not ``permitted`` gives no row to a public
  Store, and one with none recorded gives none to a shared Hybrid's Increment.
- A one-source Increment is generated exactly as before: no ``sources``, no sidecar, and
  a receipt contract without the shared keys.

The resolver is the suite's fake (``fixtures/fake_resolver.py``); every other stage is real.

Run from the repository root through the runner:
    pixi run test --suite phase-b-candidate
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Sequence
from unittest import mock

import yaml

from manifest_generation import candidate_workflow
from manifest_generation.candidate_workflow import load_candidate_configuration
from manifest_generation.acquisition_manifest import lifted_lineage
from manifest_generation.freeze import freeze as freeze_connectors
from manifest_generation.freeze import write_frozen_inventory
from manifest_generation.generate_candidate import merge_tables
from manifest_generation.release_config import ReleaseConfigError, load_release_config
from manifest_generation.completion import CompletionRecipe
from manifest_generation.region_filter import RegionPolicy
from manifest_generation.selection import parse_selection
from manifest_generation.source_inventory import read_inventory
from ogstores import bundle as bundle_module
from ogstores import increment as increment_module
from manifest_generation import resolution_agreement

import test_phase_b_candidate as sibling  # the end-to-end fixture, bound here only through the module
from test_phase_b_candidate import (  # sibling suite's fixture helpers
    ACQUISITION_MANIFEST_HEADER,
    FROZEN_AT,
    META_TEMPLATE,
    OUTCOMES,
    REPO_ROOT,
    SELECTION,
    SOURCE_METADATA_HEADER,
    STORE_ID,
    STORE_KEY,
    _read_tsv,
    _run_cli,
    _run_cli_subprocess,
    _sha256_bytes,
    _write_tsv,
)

LEGACY = "opengwas-ieu-ab"
LEGACY_SNAPSHOT = "opengwas-ieu-ab-fixture"
#: The legacy collection's Analyses; GCST90000006 is also the GWAS Catalog's, with other bytes.
LEGACY_IDS = ("ieu-a-1", "ieu-a-2", "ieu-a-3")
BOTH = "GCST90000006"
PERMITTED = {
    "terms": "OpenGWAS data-use terms (fixture)", "url": "https://example.invalid/terms",
    "read_on": "2026-12-27", "status": "permitted",
}


def _edit_config(path: Path, edit) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    edit(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def _share(document: dict) -> None:
    document["shared_hybrid"] = True
    document["source_collection"]["redistribution"] = dict(PERMITTED)


def _declare_on_bundle(bundle_dir: Path, config_path: Path, ancestry: str = "EUR") -> None:
    """The owner's declaration on the bundle itself (ADR 0046 §1, §2): release.yaml shared_hybrid.

    Its ancestry, and the shared policy of the reviewed config, as ``--print-shared-declaration``
    prints them: the Store's receipt predates ``shared_policy_digest``, so this is the pin.
    """
    path = bundle_dir / "release.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    declared = candidate_workflow.shared_hybrid_declaration(load_candidate_configuration(config_path, REPO_ROOT))
    document["shared_hybrid"] = {**declared, "ancestry": ancestry}
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")



def _conversion_receipt(row: dict[str, str]) -> dict:
    """A converter's record of lifting a fixture file from GRCh37 (the form of `<id>.conversion.json`)."""
    return {
        "analysis_id": row["source_analysis_id"], "converter_version": 1,
        "tools": "bcftools 1.22; liftover plugin 2024-09-27",
        "grch37_sha256": "3" * 64, "grch38_sha256": "8" * 64, "chain_sha256": "c" * 64,
        "source_file": f"/fixture/gwas-vcf/{row['source_analysis_id']}.vcf.gz", "source_sha256": "0" * 64,
        "output_file": row["location"], "output_sha256": row["sha256"], "output_bytes": int(row["bytes"]),
        "rows_read": 1000, "rows_written": 992, "rows_lost": 8,
        "lost_by_reason": {"UnmappedAnchors": 7, "neither_allele_is_grch38_reference": 1},
    }

class SharedHybridIncrementTests(unittest.TestCase):
    """Two Source Collections, one Increment: generated, checked, folded and planned."""

    ADDED = sibling.IncrementEndToEndTests.ADDED
    tearDown = sibling.IncrementEndToEndTests.tearDown
    selection = sibling.IncrementEndToEndTests.selection

    def setUp(self) -> None:
        sibling.IncrementEndToEndTests.setUp(self)  # type: ignore[arg-type]
        # Declared shared after its bundle was emitted, as OGS-00011's owner would.
        _edit_config(self.fixture.config_path, _share)
        _declare_on_bundle(self.bundle_dir, self.fixture.config_path)
        self.legacy_config = self.legacy_collection()

    def configure(self) -> None:
        """The parent's release config, before its base run: the fixture's own."""

    def legacy_collection(self, twins: dict[str, Path] | None = None, lifted: tuple[str, ...] = (),
                          labels: dict[str, tuple[str, str]] | None = None,
                          units: dict[str, str] | None = None) -> Path:
        """A second Source Collection, frozen, with a release config sharing the bundle's policy.

        ``twins`` adds Analyses whose files are copies of the bytes they name; ``lifted`` names
        Analyses whose files were converted from GRCh37, each with its conversion receipt; ``labels``
        gives an Analysis another Source Ancestry Label and super-population; ``units`` writes the
        ``original_effect_scale`` column, each Analysis's unit (blank where not given)."""
        twins = twins or {}
        labels = labels or {}
        root = self.fixture.root / "legacy"
        shutil.rmtree(root, ignore_errors=True)
        mirror = root / "mirror"
        mirror.mkdir(parents=True)
        acquired, described = [], []
        for analysis_id in (*LEGACY_IDS, BOTH, *twins):
            body = twins[analysis_id].read_bytes() if analysis_id in twins else f"legacy-body-{analysis_id}\n".encode()
            data = mirror / f"{analysis_id}.h.tsv.gz"
            data.write_bytes(body)
            meta = mirror / f"{analysis_id}.h.tsv.gz-meta.yaml"
            meta.write_text(META_TEMPLATE.format(analysis_id=analysis_id), encoding="utf-8")
            acquired.append({
                "source_analysis_id": analysis_id, "status": "ok", "location": str(data), "bytes": str(len(body)),
                "sha256": _sha256_bytes(body), "source_url": f"https://example.invalid/{analysis_id}",
                "sidecar_location": str(meta), "sidecar_url": f"https://example.invalid/{analysis_id}.meta",
                "sidecar_bytes": str(meta.stat().st_size),
            })
            described.append({
                "source_analysis_id": analysis_id, "source_trait_label": f"Legacy trait {analysis_id}",
                "source_trait_ontology_id": "http://purl.obolibrary.org/obo/MONDO_0005148",
                "source_trait_ontology_label": f"mapped {analysis_id}",
                "source_ancestry_label": labels.get(analysis_id, ("European", "EUR"))[0],
                "source_superpopulation": labels.get(analysis_id, ("European", "EUR"))[1],
                "study_design": "quantitative", "sample_size": "20000",
                "n_cases": "", "n_controls": "", "genotyping_technology": "", "publication_pmid": "23456789",
                "first_author": "Author B", "store_key": STORE_KEY,
            })
        acquisition = root / "acquisition-manifest.tsv"
        metadata = root / "source-metadata.tsv"
        columns = list(ACQUISITION_MANIFEST_HEADER)
        if lifted:
            columns += ["original_location", "original_sha256", "reformat_tool", "lift"]
            for row in acquired:
                if row["source_analysis_id"] in lifted:
                    receipt = mirror / f"{row['source_analysis_id']}.conversion.json"
                    receipt.write_text(json.dumps(_conversion_receipt(row)), encoding="utf-8")
                    row.update(lifted_lineage(receipt, acquired_sha256=row["sha256"]))
        # JSON cells are written as they are: the connector reads no quoting.
        acquisition.write_text("".join("\t".join(r) + "\n" for r in [
            columns, *([row.get(c, "") for c in columns] for row in acquired)]), encoding="utf-8")
        if units is not None:
            for row in described:
                row["original_effect_scale"] = units.get(row["source_analysis_id"], "")
        _write_tsv(metadata, list(SOURCE_METADATA_HEADER) + (["original_effect_scale"] if units is not None else []),
                   described)
        inventory = root / "inventory"
        inventory.mkdir()
        frozen = freeze_connectors(
            snapshot_id=LEGACY_SNAPSHOT, source_collection_id=LEGACY, metadata_table=metadata,
            acquisition_manifest=acquisition, selection=parse_selection(SELECTION), frozen_at=FROZEN_AT,
        )
        write_frozen_inventory(frozen, inventory / f"{LEGACY_SNAPSHOT}.tsv", inventory / f"{LEGACY_SNAPSHOT}.meta.yaml")
        config = root / "release-legacy.yaml"
        shutil.copyfile(self.fixture.config_path, config)

        def legacy(document: dict) -> None:
            document["label"] = "legacy-collection"
            document["source_collection"] = {
                "source_collection_id": LEGACY,
                "connectors": {"source_metadata_table": str(metadata), "acquisition_manifest": str(acquisition)},
                "inventory": {"snapshot_id": LEGACY_SNAPSHOT, "directory": str(inventory)},
                "redistribution": dict(PERMITTED),
            }
            # Its own reviewed table and defaults: recorded, and free to differ (ADR 0046 §2).
            document["defaults"]["license"] = "OpenGWAS terms (fixture)"
            table = root / "p-value-tests.tsv"
            table.write_text("analysis_id\tp_value_test\treason\nieu-a-3\twald_1df\treviewed (fixture)\n",
                             encoding="utf-8")
            document["release_policy"]["p_value_tests"] = str(table)
            # effect-scale-screen's pass for each file the inventory froze (ADR 0046 §9).
            screen = root / "effect-scale-screen.tsv"
            _write_tsv(screen, ["analysis_id", "checksum", "declared_scale", "scale_status", "measured_status",
                                "n_status"], [
                {"analysis_id": row.analysis_id, "checksum": row.sha256, "declared_scale": "sd",
                 "scale_status": "pass", "measured_status": "pass", "n_status": "pass"}
                for row in read_inventory(inventory / f"{LEGACY_SNAPSHOT}.tsv")])
            document["release_policy"]["effect_scale_screen"] = str(screen)

        _edit_config(config, legacy)
        outcomes = json.loads(self.fixture.outcomes_path.read_text(encoding="utf-8"))
        outcomes["ieu-a-2"] = {"assigned_ancestry": "EAS"}
        self.fixture.outcomes_path.write_text(json.dumps(outcomes), encoding="utf-8")
        return config

    def shared(self, ids: Sequence[str], *extra: str, configs: Sequence[Path] | None = None, **kwargs):
        collections = [self.legacy_config] if configs is None else configs
        return _run_cli(
            self.fixture, "--increment", "--reason", "legacy datasets join",
            "--selection", str(self.selection(ids)),
            *(token for config in collections for token in ("--collection-config", str(config))),
            *extra, **kwargs,
        )

    def increment_dir(self) -> Path:
        return self.bundle_dir / "increments" / "0001"

    def assertRefused(self, result, fragment: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(fragment, result.stderr)
        self.assertFalse((self.bundle_dir / "increments").exists())

    # -- seam 1 ------------------------------------------------------------------------------

    def test_a_shared_increment_needs_a_licence_only_for_the_rows_each_collection_takes(self) -> None:
        """Each collection's licence table is checked against its share of the roster, not its inventory (#647)."""
        own = sibling.write_licence_table(self.fixture.config_path, self.fixture.root / "licences", "gwas-catalog-ssf",
                                          {"GCST90000004": "CC0-1.0", "GCST90000005": "CC-BY-NC-ND-4.0"})
        _declare_on_bundle(self.bundle_dir, self.fixture.config_path)
        sibling.write_licence_table(self.legacy_config, own.parent, LEGACY, {"ieu-a-1": "OpenGWAS-owner-permission"})
        roster = (*self.ADDED, "ieu-a-1", "ieu-a-2")
        self.assertRefused(self.shared(roster), "ieu-a-2: 1 studies have no row in the licence table")
        sibling.write_licence_table(self.legacy_config, own.parent, LEGACY,
                                    {"ieu-a-1": "OpenGWAS-owner-permission", "ieu-a-2": "OpenGWAS-owner-permission"})
        result = self.shared(roster)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = {r["analysis_id"]: r["license"] for r in _read_tsv(self.increment_dir() / "analyses.tsv")}
        self.assertEqual(rows, {"GCST90000004": "CC0-1.0", "GCST90000005": "CC-BY-NC-ND-4.0",
                                "ieu-a-1": "OpenGWAS-owner-permission", "ieu-a-2": "OpenGWAS-owner-permission"})

    def test_two_collections_are_generated_into_one_increment_each_row_naming_its_own(self) -> None:
        roster = (*self.ADDED, "ieu-a-1", "ieu-a-2")
        result = self.shared(roster, "--require-added", "ieu-a-1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        directory = self.increment_dir()
        rows = _read_tsv(directory / "analyses.tsv")
        self.assertEqual([r["analysis_id"] for r in rows], list(roster))
        self.assertEqual([r["analysis_index"] for r in rows], ["0", "1", "2", "3"])
        by_id = {r["analysis_id"]: r for r in rows}
        self.assertEqual(by_id["ieu-a-1"]["exclude_from_build"], "")
        self.assertIn("ancestry_not_eur", by_id["ieu-a-2"]["inclusion_reason"])
        # Each collection's own defaults render its own rows.
        self.assertEqual(by_id["ieu-a-1"]["license"], "OpenGWAS terms (fixture)")
        self.assertEqual(by_id["GCST90000004"]["license"], "fixture license")

        named = _read_tsv(directory / "sidecars" / increment_module.SOURCE_COLLECTIONS_SIDECAR)
        self.assertEqual(
            [(r["analysis_id"], r["source_collection_id"]) for r in named],
            [("GCST90000004", "gwas-catalog-ssf"), ("GCST90000005", "gwas-catalog-ssf"),
             ("ieu-a-1", LEGACY), ("ieu-a-2", LEGACY)],
        )
        for name in ("ancestry.tsv", "quality_checks.tsv", "source_readiness.tsv"):
            self.assertEqual({r["analysis_id"] for r in _read_tsv(directory / "sidecars" / name)}, set(roster), name)

        declaration = yaml.safe_load((directory / "increment.yaml").read_text(encoding="utf-8"))
        snapshot = declaration["source_snapshot"]
        own = load_candidate_configuration(self.fixture.config_path, REPO_ROOT)
        legacy = load_candidate_configuration(self.legacy_config, REPO_ROOT)
        self.assertEqual(snapshot["shared_policy_digest"], candidate_workflow.shared_policy_digest(own))
        self.assertEqual(candidate_workflow.shared_policy_digest(legacy), snapshot["shared_policy_digest"])
        sources = {s["source_collection_id"]: s for s in snapshot["sources"]}
        self.assertEqual(list(sources), ["gwas-catalog-ssf", LEGACY])
        self.assertEqual(sources[LEGACY]["inventory_snapshot_id"], LEGACY_SNAPSHOT)
        self.assertEqual(sources[LEGACY]["rows"], 2)
        self.assertEqual(sources[LEGACY]["redistribution"], PERMITTED)
        # The per-collection tables differ, and each is recorded.
        self.assertNotEqual(sources[LEGACY]["collection_policy_digest"], sources["gwas-catalog-ssf"]["collection_policy_digest"])
        self.assertEqual(sources[LEGACY]["collection_policy_digest"], candidate_workflow.collection_policy_digest(legacy))

        # Each collection resolved into its own Resolution Area, under its own receipt.
        for collection, ids in (("gwas-catalog-ssf", self.ADDED), (LEGACY, ("ieu-a-1", "ieu-a-2"))):
            receipt_path = Path(sources[collection]["resolver_receipt"])
            self.assertEqual(receipt_path.parent.parent.name, collection)
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt["analysis_ids"], list(ids))
            self.assertEqual(Path(receipt["resolution_area"]), self.fixture.resolution_root / collection)
            self.assertEqual(receipt["contract"]["shared_policy_digest"], snapshot["shared_policy_digest"])
            self.assertEqual(receipt["contract"]["redistribution"], PERMITTED)
            self.assertEqual(sources[collection]["resolver"]["settings_digest"], receipt["resolver"]["settings_digest"])

        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        self.assertEqual(list(bundle_module.check(loaded, registry_root=self.fixture.registry_root)), [])
        self.assertEqual(
            [(s["source_collection_id"], s["increment"]) for s in increment_module.store_sources(
                loaded, inventory_dirs=[Path(yaml.safe_load(self.fixture.config_path.read_text())
                                             ["source_collection"]["inventory"]["directory"])])],
            [("gwas-catalog-ssf", None)], "an unpublished increment adds no source to the Store",
        )

        self.accept()
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        self.assertEqual(list(bundle_module.check(loaded, registry_root=self.fixture.registry_root)), [])
        folded = increment_module.fold(loaded, 1)
        folded_ids = [line.split("\t")[1] for line in folded["analyses.tsv"].splitlines()[1:]]
        self.assertEqual(folded_ids[-4:], list(roster))
        self.assertNotIn(f"sidecars/{increment_module.SOURCE_COLLECTIONS_SIDECAR}", folded)
        planned = self.plan()
        self.assertEqual(planned.source_manifest, directory / "analyses.tsv")

    def test_a_collections_observed_only_decisions_reach_the_plan_and_the_fold(self) -> None:
        """A legacy dataset declared not_imputed stays Observed-Only (ADR 0046 §3, review blocker 5)."""
        table = self.fixture.root / "legacy" / "not-imputed.json"
        reason = "targeted array: sparse rows, left Observed-Only (fixture)"
        table.write_text(json.dumps({"ieu-a-1": reason, "ieu-a-3": reason}), encoding="utf-8")
        _edit_config(self.legacy_config, lambda d: d["release_policy"].update(not_imputed=str(table)))
        result = self.shared((*self.ADDED, "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        carried = self.increment_dir() / "sidecars" / increment_module.NOT_IMPUTED_NAME
        # Only the names the Increment builds: ieu-a-3 is not in it.
        self.assertEqual(json.loads(carried.read_text(encoding="utf-8")), {"ieu-a-1": reason})

        self.accept()
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        self.assertEqual(list(bundle_module.check(loaded, registry_root=self.fixture.registry_root)), [])
        folded = increment_module.fold(loaded, 1)
        self.assertEqual(json.loads(folded[bundle_module.NOT_IMPUTED_SIDECAR]), {"ieu-a-1": reason})
        self.assertEqual(yaml.safe_load(folded["build.yaml"])["not_imputed"]["sha256"],
                         _sha256_bytes(folded[bundle_module.NOT_IMPUTED_SIDECAR].encode()))
        self.assertEqual(increment_module.not_imputed_change(loaded, 1)["added"], ["ieu-a-1"])
        planned = self.plan()
        complete = next(step for step in planned.steps if step.name.endswith("-complete"))
        self.assertEqual(complete.argv[complete.argv.index("--not-imputed") + 1], str(carried))
        self.assertIn(carried, complete.inputs)

    def test_a_disagreeing_source_label_needs_a_reviewers_admission_of_its_file(self) -> None:
        """ADR 0046 §5: a fit to EUR does not admit a Mixed or an East Asian label on its own (#647)."""
        self.legacy_config = self.legacy_collection(labels={"ieu-a-1": ("Mixed", ""), "ieu-a-3": ("East Asian", "EAS")})
        outcomes = json.loads(self.fixture.outcomes_path.read_text(encoding="utf-8"))
        outcomes["ieu-a-3"] = {"assigned_ancestry": "EUR"}
        self.fixture.outcomes_path.write_text(json.dumps(outcomes), encoding="utf-8")
        result = self.shared((*self.ADDED, "ieu-a-1", "ieu-a-3"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = {r["analysis_id"]: r for r in _read_tsv(self.increment_dir() / "analyses.tsv")}
        excluded = {r["analysis_id"]: r for r in _read_tsv(self.increment_dir() / "sidecars" / "exclusions.tsv")}
        for analysis_id, said in (("ieu-a-1", "'Mixed' is mixed"), ("ieu-a-3", "'East Asian' names EAS")):
            self.assertEqual(rows[analysis_id]["exclude_from_build"], "true")
            self.assertEqual(excluded[analysis_id]["reason"], "ancestry_label_unreviewed")
            self.assertIn(said, excluded[analysis_id]["detail"])
        shutil.rmtree(self.bundle_dir / "increments")

        # A row for the file read admits it; a row for other bytes does not.
        sha = {r.analysis_id: r.sha256 for r in read_inventory(
            self.fixture.root / "legacy" / "inventory" / f"{LEGACY_SNAPSHOT}.tsv")}
        table = self.fixture.root / "legacy" / "ancestry-admissions.tsv"
        _write_tsv(table, ["analysis_id", "source_sha256", "source", "reason"], [
            {"analysis_id": "ieu-a-1", "source_sha256": sha["ieu-a-1"], "source": "owner (fixture)",
             "reason": "the paper analysed its non-European samples apart"},
            {"analysis_id": "ieu-a-3", "source_sha256": "0" * 64, "source": "owner (fixture)",
             "reason": "another file"}])
        _edit_config(self.legacy_config, lambda d: d["release_policy"].update(ancestry_admissions=str(table)))
        result = self.shared((*self.ADDED, "ieu-a-1", "ieu-a-3"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = {r["analysis_id"]: r for r in _read_tsv(self.increment_dir() / "analyses.tsv")}
        self.assertEqual(rows["ieu-a-1"]["exclude_from_build"], "")
        self.assertEqual(rows["ieu-a-1"]["assigned_ancestry"], "EUR")
        self.assertEqual(rows["ieu-a-3"]["exclude_from_build"], "true")
        detail = {r["analysis_id"]: r for r in _read_tsv(self.increment_dir() / "sidecars" / "exclusions.tsv")}
        self.assertIn("is for " + "0" * 64, detail["ieu-a-3"]["detail"])

    def test_the_sources_own_unit_is_reported_and_a_blank_one_is_never_defaulted(self) -> None:
        """ieu-b-38's effects are in mm Hg, not SD: the source's unit is reported apart from the stored scale (#647)."""
        self.legacy_config = self.legacy_collection(units={"ieu-a-1": "mmHg", "ieu-a-2": "not stated", "ieu-a-3": ""})
        result = self.shared((*self.ADDED, "ieu-a-1", "ieu-a-3"))
        self.assertRefused(result, "ieu-a-3: its source states no readable unit")
        self.assertNotIn("ieu-a-1:", result.stderr)

        # A unit the source does not state goes in as what is known, never as a default (fix round 2).
        result = self.shared((*self.ADDED, "ieu-a-1", "ieu-a-2"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = {r["analysis_id"]: r for r in _read_tsv(self.increment_dir() / "analyses.tsv")}
        self.assertEqual((rows["ieu-a-1"]["original_effect_scale"], rows["ieu-a-1"]["stored_effect_scale"]), ("mmHg", "sd"))
        self.assertEqual((rows["ieu-a-2"]["original_effect_scale"], rows["ieu-a-2"]["stored_effect_scale"]),
                         ("not stated", "sd"))
        # A collection that does not carry the column reports its method tier's, as before.
        self.assertEqual(rows["GCST90000004"]["original_effect_scale"], "log_or")

    def test_a_lifted_source_carries_its_conversion_into_the_increment_and_the_fold(self) -> None:
        """The conversion receipt is bound in acquisition and its lift reaches the bundle (ADR 0046 §3, blocker 7)."""
        self.legacy_config = self.legacy_collection(lifted=("ieu-a-1",))
        result = self.shared((*self.ADDED, "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        carried = _read_tsv(self.increment_dir() / "sidecars" / increment_module.SOURCE_LIFTS_NAME)
        self.assertEqual([r["analysis_id"] for r in carried], ["ieu-a-1"])
        row = _read_tsv(self.increment_dir() / "analyses.tsv")
        checksum = next(r["checksum"] for r in row if r["analysis_id"] == "ieu-a-1")
        receipt = self.fixture.root / "legacy" / "mirror" / "ieu-a-1.conversion.json"
        self.assertEqual(
            {k: carried[0][k] for k in ("original_sha256", "sha256", "chain_sha256", "source_reference_sha256",
                                        "target_reference_sha256", "rows_read", "rows_lost", "lost_by_reason",
                                        "receipt_sha256")},
            {"original_sha256": "0" * 64, "sha256": checksum, "chain_sha256": "c" * 64,
             "source_reference_sha256": "3" * 64, "target_reference_sha256": "8" * 64, "rows_read": "1000",
             "rows_lost": "8", "lost_by_reason": '{"UnmappedAnchors":7,"neither_allele_is_grch38_reference":1}',
             "receipt_sha256": _sha256_bytes(receipt.read_bytes())})

        self.accept()
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        self.assertEqual(list(bundle_module.check(loaded, registry_root=self.fixture.registry_root)), [])
        folded = increment_module.fold(loaded, 1)
        self.assertEqual([line.split("\t")[0] for line in folded[bundle_module.SOURCE_LIFTS_SIDECAR].splitlines()],
                         ["analysis_id", "ieu-a-1"])

    def test_a_lift_whose_losses_do_not_add_up_is_refused_in_acquisition(self) -> None:
        receipt = self.fixture.root / "bad.conversion.json"
        record = _conversion_receipt({"source_analysis_id": "x", "location": "/x", "sha256": "a" * 64, "bytes": "1"})
        for change, message in (
            ({"lost_by_reason": {"UnmappedAnchors": 7}}, "lost_by_reason adds to 7, not rows_lost 8"),
            ({"rows_written": 990}, "rows_read less rows_lost is not rows_written 990"),
            ({"output_sha256": "b" * 64}, "not the acquired file"),
        ):
            with self.subTest(message):
                receipt.write_text(json.dumps(record | change), encoding="utf-8")
                with self.assertRaisesRegex(Exception, re.escape(message)):
                    lifted_lineage(receipt, acquired_sha256="a" * 64)

    def test_bundle_check_refuses_an_observed_only_name_the_increment_does_not_build(self) -> None:
        result = self.shared((*self.ADDED, "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        carried = self.increment_dir() / "sidecars" / increment_module.NOT_IMPUTED_NAME
        carried.write_text(json.dumps({"ieu-a-3": "not built here"}), encoding="utf-8")
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        found = list(bundle_module.check(loaded, registry_root=self.fixture.registry_root))
        self.assertTrue(any("not_imputed.json names ieu-a-3, which it does not build" in e for e in found), found)

    def accept(self) -> None:
        directory = self.increment_dir()
        (directory / increment_module.SOURCE_RECORD_FILE).write_text(json.dumps({
            "rsid_conflict_policy": "drop", "source_assembly": "hg38", "variant_reference_sha256": "c" * 64,
            "reference_panel_sha256": None, "ld_panel_digest": "ldpanel:" + "e" * 64, "indexed_subsets": {},
            "attested_by": "Owner Name", "evidence": {key: "fixture attestation" for key in (
                "rsid_conflict_policy", "source_assembly", "variant_reference_sha256", "reference_panel_sha256",
                "ld_panel_digest")} | {"indexed_subsets": {}},
        }), encoding="utf-8")
        declaration = yaml.safe_load((directory / increment_module.INCREMENT_FILE).read_text(encoding="utf-8"))
        reviewed = [r["analysis_id"] for r in _read_tsv(directory / "analyses.tsv")]
        declaration.update(status="accepted", acceptance={
            "accepted_by": "Owner Name", "accepted_at": "2026-12-27T00:00:00Z",
            "reviewed_analysis_ids": reviewed, "content_sha256": increment_module.content_sha256(directory)})
        (directory / increment_module.INCREMENT_FILE).write_text(yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8")

    def plan(self):
        from ogstores import manifest as manifest_module, paths as paths_module
        from ogstores.increment_plan import plan_increment

        build = yaml.safe_load((self.bundle_dir / "build.yaml").read_text(encoding="utf-8"))
        build["build"].setdefault("options", {})["variant-reference"] = str(self.fixture.root / "variants.tsv")
        (self.bundle_dir / "build.yaml").write_text(yaml.safe_dump(build, sort_keys=False), encoding="utf-8")
        artifacts = self.fixture.root / "artifacts"
        manifest_module.materialise_build_manifest(
            self.bundle_dir / "analyses.tsv", paths_module.build_manifest_path(STORE_ID, root=artifacts),
            paths_module.build_manifest_sidecar_path(STORE_ID, root=artifacts))
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        return plan_increment(loaded, 1, artifacts, source_format="0.3.0")

    def test_the_declaration_names_copies_a_later_run_cannot_change(self) -> None:
        """Receipts and preflight reports are kept by content when emitted (review blocker 9).

        Each receipt records the resolved path of the config it was made under, so a config whose
        path holds a space is found again (#643 F2 review: the re-joined command split it).
        """
        spaced = self.legacy_config.with_name("release legacy.yaml")
        self.legacy_config.rename(spaced)
        result = self.shared((*self.ADDED, "ieu-a-1"), configs=[spaced])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        declaration = yaml.safe_load((self.increment_dir() / "increment.yaml").read_text(encoding="utf-8"))
        work = self.fixture.work_root / STORE_ID / "increment" / "sources"
        configs = {LEGACY: spaced.resolve(), "gwas-catalog-ssf": self.fixture.config_path.resolve()}
        for source in declaration["source_snapshot"]["sources"]:
            receipt = Path(source["resolver_receipt"])
            collection = source["source_collection_id"]
            self.assertEqual(Path(json.loads(receipt.read_text(encoding="utf-8"))["resolver"]["config"]),
                             configs[collection])
            self.assertEqual(receipt.parent, self.fixture.resolution_root / collection / "evidence")
            self.assertEqual(receipt.name, f"{source['resolver_receipt_sha256']}.json")
            # The next resolve rewrites the run's own receipt; the recorded copy is untouched.
            (work / collection / "resolver" / "resolution_receipt.json").write_text("{}", encoding="utf-8")
            self.assertEqual(_sha256_bytes(receipt.read_bytes()), source["resolver_receipt_sha256"])
            self.assertTrue(Path(source["preflight_report"]).is_relative_to(self.fixture.resolution_root / collection))

    def test_a_published_increment_adds_its_collections_to_the_stores_sources(self) -> None:
        result = self.shared(("GCST90000004", "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        inc = increment_module.get(loaded, 1)
        published = increment_module.Increment(inc.number, inc.root, {**inc.document, "status": "published"})
        inventories = [Path(yaml.safe_load(self.fixture.config_path.read_text())["source_collection"]["inventory"]["directory"])]
        self.assertEqual(
            [(s["source_collection_id"], s["inventory_snapshot_id"], s["increment"])
             for s in increment_module.store_sources(loaded, [published], inventory_dirs=inventories)],
            [("gwas-catalog-ssf", loaded.release["source_snapshot_id"], None), ("gwas-catalog-ssf", "fixture-snapshot", 1),
             (LEGACY, LEGACY_SNAPSHOT, 1)],
        )
        # A collection that cannot be named from its frozen inventory is refused, never returned blank.
        with self.assertRaisesRegex(increment_module.IncrementError, "cannot be named"):
            increment_module.store_sources(loaded, [published], inventory_dirs=[self.fixture.root / "nowhere"])

    # -- seam 2: refusals --------------------------------------------------------------------

    def test_a_store_that_is_not_shared_may_not_name_a_second_collection(self) -> None:
        _edit_config(self.fixture.config_path, lambda d: d.pop("shared_hybrid"))
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-1")), "does not declare shared_hybrid")

    def test_the_bundle_not_the_config_says_a_store_is_shared(self) -> None:
        """A config's declaration alone admits no second collection: the bundle carries it (ADR 0046 §1)."""
        release = self.bundle_dir / "release.yaml"
        document = yaml.safe_load(release.read_text(encoding="utf-8"))
        document.pop("shared_hybrid")
        release.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-1")),
                           "its bundle's release.yaml declares no shared_hybrid")

    def test_bundle_check_refuses_sources_in_a_store_not_declared_shared(self) -> None:
        """Standalone emit can't bypass the rule: the Increment contract reads the bundle's declaration."""
        result = self.shared((*self.ADDED, "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        release = self.bundle_dir / "release.yaml"
        document = yaml.safe_load(release.read_text(encoding="utf-8"))
        document.pop("shared_hybrid")
        release.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        found = list(bundle_module.check(loaded, registry_root=self.fixture.registry_root))
        self.assertTrue(any("is not a shared Hybrid: release.yaml declares no shared_hybrid" in e for e in found), found)

    def test_a_shared_hybrid_has_one_ancestry(self) -> None:
        release = self.bundle_dir / "release.yaml"
        document = yaml.safe_load(release.read_text(encoding="utf-8"))
        document["shared_hybrid"]["ancestry"] = "multi-ancestry"
        release.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        found = list(bundle_module.check(loaded, registry_root=self.fixture.registry_root))
        self.assertTrue(any(f"{STORE_ID}: release.yaml shared_hybrid.ancestry is 'multi-ancestry': a shared Hybrid "
                            "has one ancestry" in e for e in found), found)

    def test_a_collection_config_that_does_not_declare_itself_shared_is_refused(self) -> None:
        _edit_config(self.legacy_config, lambda d: d.pop("shared_hybrid"))
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-1")), "does not declare shared_hybrid")

    def test_a_shared_setting_that_differs_is_refused_naming_it(self) -> None:
        cases = (
            (lambda d: d["ancestry_assignment"]["gates"].update(tau=0.4), "resolver --tau"),
            (lambda d: d["defaults"].update(maf_threshold=0.05), "defaults.maf_threshold"),
            (lambda d: d["release_policy"].update(selection_superpopulation="EAS"),
             "release_policy.selection_superpopulation"),
            (lambda d: d.update(quality_checks={"build_eligible_rows": 2}), "quality_checks"),
            # The build reads every row with the parent's Column Map, so another map is refused.
            (lambda d: (d["build"]["options"].update({"source-reader-capability": "opengwasdb.column-map"}),
                        d.update(column_map={"builtin": "finngen-r13"})), "resolver --column-map"),
        )
        original = self.legacy_config.read_text(encoding="utf-8")
        for edit, setting in cases:
            with self.subTest(setting=setting):
                self.legacy_config.write_text(original, encoding="utf-8")
                _edit_config(self.legacy_config, edit)
                result = self.shared((*self.ADDED, "ieu-a-1"))
                self.assertRefused(result, setting)
                self.assertIn("does not share the bundle's policy", result.stderr)

    def test_a_collection_whose_terms_are_not_permitted_gives_no_row_to_a_public_store(self) -> None:
        """Refused before anything is resolved: no record of either collection is made."""
        for status in ("unknown", "refused"):
            with self.subTest(status=status):
                _edit_config(self.legacy_config,
                             lambda d: d["source_collection"]["redistribution"].update(status=status))
                self.assertRefused(self.shared((*self.ADDED, "ieu-a-1")),
                                   f"redistribution terms are {status!r} (https://example.invalid/terms, read "
                                   "2026-12-27); only permitted enters a public Store, and having been in legacy "
                                   "OpenGWAS is not evidence")
                self.assertFalse((self.fixture.resolution_root / LEGACY).exists())
        _edit_config(self.legacy_config, lambda d: d["source_collection"].pop("redistribution"))
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-1")),
                           "records no redistribution terms (source_collection.redistribution)")
        self.assertFalse((self.fixture.resolution_root / LEGACY).exists())

    def test_terms_are_judged_by_the_bundles_posture_not_the_configs(self) -> None:
        """A config saying controlled does not let refused terms into a public bundle (ADR 0046 §6)."""
        for config in (self.fixture.config_path, self.legacy_config):
            _edit_config(config, lambda d: d.update(access_posture="controlled"))
        _edit_config(self.legacy_config, lambda d: d["source_collection"]["redistribution"].update(status="refused"))
        # The owner declares the policy the configs share; the bundle's release.yaml still says public.
        _declare_on_bundle(self.bundle_dir, self.fixture.config_path)
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-1")), "redistribution terms are 'refused'")

    def test_terms_read_on_a_date_to_come_are_refused(self) -> None:
        _edit_config(self.legacy_config, lambda d: d["source_collection"]["redistribution"].update(read_on="2099-01-01"))
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-1")), "read_on 2099-01-01, a date still to come")

    def test_a_one_source_increment_into_a_public_shared_hybrid_needs_permitted_terms(self) -> None:
        for status in ("unknown", None):
            with self.subTest(status=status):
                def terms(d, status=status):
                    d["access_posture"] = "controlled"
                    if status is None:
                        d["source_collection"].pop("redistribution", None)
                    else:
                        d["source_collection"]["redistribution"] = {**PERMITTED, "status": status}
                _edit_config(self.fixture.config_path, terms)
                _declare_on_bundle(self.bundle_dir, self.fixture.config_path)
                result = _run_cli(self.fixture, "--increment", "--reason", "one source", "--selection",
                                  str(self.selection(self.ADDED)))
                self.assertRefused(result, "redistribution terms are 'unknown'" if status else
                                   "records no redistribution terms")

    def test_a_controlled_store_takes_a_collection_whose_terms_are_unknown(self) -> None:
        """Only a public Store needs `permitted` (ADR 0046 §6); the terms are still recorded."""
        for config in (self.fixture.config_path, self.legacy_config):
            _edit_config(config, lambda d: d.update(access_posture="controlled"))
        _edit_config(self.legacy_config, lambda d: d["source_collection"]["redistribution"].update(status="unknown"))
        release = self.bundle_dir / "release.yaml"
        release.write_text(release.read_text(encoding="utf-8").replace("access_posture: public", "access_posture: controlled"),
                           encoding="utf-8")
        _declare_on_bundle(self.bundle_dir, self.fixture.config_path)
        result = self.shared((*self.ADDED, "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        declaration = yaml.safe_load((self.increment_dir() / "increment.yaml").read_text(encoding="utf-8"))
        self.assertEqual(declaration["source_snapshot"]["sources"][1]["redistribution"]["status"], "unknown")

    def test_an_analysis_id_two_collections_hold_is_refused_naming_both(self) -> None:
        self.assertRefused(self.shared(("ieu-a-1", BOTH)), f"{BOTH} (gwas-catalog-ssf and {LEGACY})")

    def test_the_same_bytes_under_two_ids_go_to_alias_review(self) -> None:
        """A legacy copy of a GWAS Catalog file is one study, not two Analyses (review blocker 6)."""
        acquired = {r["source_analysis_id"]: r for r in _read_tsv(self.fixture.acquisition_manifest_path)}
        self.legacy_config = self.legacy_collection(twins={"ieu-a-9": Path(acquired["GCST90000005"]["location"])})
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-9")),
                           "same bytes under two ids, which go to alias review, not in as two Analyses: "
                           f"['GCST90000005 (gwas-catalog-ssf) and ieu-a-9 ({LEGACY})']")

    def test_an_id_no_collection_holds_and_a_collection_with_no_row_are_refused(self) -> None:
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-99")), "not in any frozen Source Inventory: ['ieu-a-99']")
        self.assertRefused(self.shared(self.ADDED), "takes no Analysis from release-legacy.yaml")

    def test_collection_config_needs_increment(self) -> None:
        result = _run_cli(self.fixture, "--collection-config", str(self.legacy_config))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--collection-config applies only with --increment", result.stderr)

    def test_bundle_check_refuses_a_row_naming_an_undeclared_collection_and_unpermitted_terms(self) -> None:
        result = self.shared((*self.ADDED, "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        directory = self.increment_dir()
        sidecar = directory / "sidecars" / increment_module.SOURCE_COLLECTIONS_SIDECAR
        declaration_path = directory / increment_module.INCREMENT_FILE
        sidecar_text, declaration_text = sidecar.read_text(encoding="utf-8"), declaration_path.read_text(encoding="utf-8")

        def errors() -> list[str]:
            loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
            return list(bundle_module.check(loaded, registry_root=self.fixture.registry_root))

        def restore() -> None:
            sidecar.write_text(sidecar_text, encoding="utf-8")
            declaration_path.write_text(declaration_text, encoding="utf-8")

        cases = (
            (lambda: sidecar.write_text(sidecar_text.replace(f"ieu-a-1\t{LEGACY}", "ieu-a-1\telsewhere"), encoding="utf-8"),
             "row 'ieu-a-1' names Source Collection 'elsewhere', which `source_snapshot.sources` does not list"),
            (lambda: sidecar.write_text(sidecar_text + "ieu-a-1\tgwas-catalog-ssf\n", encoding="utf-8"),
             "'ieu-a-1' is named under Source Collections"),
            (lambda: sidecar.write_text(sidecar_text.replace(f"ieu-a-1\t{LEGACY}\n", ""), encoding="utf-8"),
             "rows ['ieu-a-1'] name no Source Collection"),
            (lambda: declaration_path.write_text(declaration_text.replace("status: permitted", "status: unknown", 1),
                                                 encoding="utf-8"),
             "redistribution terms are 'unknown'"),
            (lambda: sidecar.unlink(), "carries no sidecars/source_collections.tsv"),
            (lambda: declaration_path.write_text(declaration_text.replace("read_on: '2026-12-27'", "read_on: '2099-01-01'", 1),
                                                 encoding="utf-8"),
             "were read on 2099-01-01, after the Increment was made"),
        )
        for damage, fragment in cases:
            with self.subTest(fragment=fragment):
                restore()
                damage()
                found = errors()
                self.assertTrue(any(fragment in e for e in found), found)
        restore()
        self.assertEqual(errors(), [])

    # -- the resolver build moves only under a reviewed comparison (ADR 0045 §1, 27 Dec 2026) --

    def _moved_build(self, review: Path | None = None):
        moved = ("9.9.9", "f" * 64)
        patches = [mock.patch.object(candidate_workflow, "_opengwasdb_tool_identity", return_value=moved)]
        if review is not None:
            patches.append(mock.patch.object(resolution_agreement, "REVIEWED_RESOLVERS", review))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return _run_cli(self.fixture, "--increment", "--reason", "a later build", "--selection",
                            str(self.selection(self.ADDED)), extra_env={"FAKE_RESOLVER_VERSION": "9.9.9"})

    def test_another_build_is_refused_naming_both_without_a_reviewed_comparison(self) -> None:
        recorded = json.loads(self.receipt_bytes)["contract"]["opengwasdb_version"]
        self.assertRefused(self._moved_build(), f"was resolved by opengwasdb {recorded} (resolver ")
        self.assertRefused(self._moved_build(), "this release config resolves with opengwasdb 9.9.9 (resolver ffffffffffff)")

    def test_another_build_resolves_under_a_reviewed_comparison_and_records_it(self) -> None:
        contract = json.loads(self.receipt_bytes)["contract"]
        review = self.fixture.root / "reviewed-resolvers.json"
        review.write_text(json.dumps({"schema": resolution_agreement.REVIEWED_RESOLVERS_SCHEMA, "reviews": [{
            "builds": [
                {"opengwasdb_version": contract["opengwasdb_version"],
                 "opengwasdb_resolver_sha256": contract["opengwasdb_resolver_sha256"], "opengwasdb_commit": "a" * 40},
                {"opengwasdb_version": "9.9.9", "opengwasdb_resolver_sha256": "f" * 64, "opengwasdb_commit": "b" * 40},
            ],
            "reviewed": "fixture comparison", "evidence": ["fixture"], "not_covered": ["fixture"],
            "recorded": "2026-12-27",
            "confirmed": {"by": "explodecomputer", "at": "2026-12-27",
                          "where": "https://github.com/opengwas/opengwasdb-stores/issues/643"},
        }]}), encoding="utf-8")
        result = self._moved_build(review)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        declaration = yaml.safe_load((self.increment_dir() / "increment.yaml").read_text(encoding="utf-8"))
        moved = declaration["resolver"]["build_review"]
        self.assertEqual((moved["from"]["opengwasdb_version"], moved["to"]["opengwasdb_version"], moved["recorded"]),
                         (contract["opengwasdb_version"], "9.9.9", "2026-12-27"))
        # The new receipt stores the settings alone (formula 2), and they are the bundle's.
        bundle_receipt = json.loads(self.receipt_bytes)
        self.assertIsNone(candidate_workflow.receipt_settings_difference(
            bundle_receipt, load_candidate_configuration(self.fixture.config_path, REPO_ROOT)))

    def test_configs_that_agree_with_each_other_but_not_the_bundle_are_refused(self) -> None:
        """The bundle's receipt and rows hold the admission policy, not the configs (review blocker 1)."""
        cases = (
            (lambda d: d["defaults"].update(maf_threshold=0.001), "maf_threshold: the bundle's receipt records"),
            (lambda d: d.update(quality_checks={"build_eligible_rows": 1000}), "quality_checks: the bundle's receipt records"),
        )
        originals = [path.read_text(encoding="utf-8") for path in (self.fixture.config_path, self.legacy_config)]
        for edit, fragment in cases:
            with self.subTest(fragment=fragment):
                for path, text in zip((self.fixture.config_path, self.legacy_config), originals):
                    path.write_text(text, encoding="utf-8")
                    _edit_config(path, edit)
                result = self.shared((*self.ADDED, "ieu-a-1"))
                self.assertRefused(result, fragment)
                self.assertIn("admits Analyses otherwise than its bundle did", result.stderr)
                self.assertRefused(_run_cli(self.fixture, "--increment", "--reason", "one", "--selection",
                                            str(self.selection(self.ADDED))), fragment)

    def test_a_changed_setting_is_still_refused_whatever_the_build(self) -> None:
        _edit_config(self.fixture.config_path, lambda d: d["ancestry_assignment"]["gates"].update(tau=0.4))
        self.assertRefused(_run_cli(self.fixture, "--increment", "--reason", "x", "--selection",
                                    str(self.selection(self.ADDED))),
                           "are not the ones the bundle was resolved under")

    # -- review round 2: one check, on every route (manifest_generation.resolution_agreement) -----------

    def forged(self, receipt_path: Path, tau: str = "0.4") -> tuple[Path, str]:
        """A copy of ``receipt_path`` resolved at another tau, its own digest read back as a receipt's would."""
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        argv = receipt["resolver"]["argv"]
        argv[argv.index("--tau") + 1] = tau
        receipt["contract"]["gates"]["tau"] = float(tau)
        settings = resolution_agreement.receipt_settings(receipt)
        receipt["resolver"]["settings_formula"] = resolution_agreement.SETTINGS_FORMULA
        receipt["resolver"]["settings_digest"] = resolution_agreement.settings_digest(
            settings, resolution_agreement.receipt_setting_files(receipt, settings))
        forged = self.fixture.root / f"forged-{tau}.json"
        forged.write_text(json.dumps(receipt), encoding="utf-8")
        return forged, _sha256_bytes(forged.read_bytes())

    def emit_from(self, rendered: Path, ids: Sequence[str], *, configured_root: bool = False):
        """``emit --increment --from``, given the fixture's resolution root by flag, or by its environment."""
        import os
        import subprocess
        import sys
        root = str(self.fixture.resolution_root)
        return subprocess.run(
            [sys.executable, "-m", "manifest_generation.emit", STORE_ID, "--increment", "--from", str(rendered),
             "--selection", str(self.selection(ids)), "--registry-root", str(self.fixture.registry_root),
             *(() if configured_root else ("--resolution-root", root))],
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
            env={**os.environ, "OPENGWASDB_RESOLUTION_ROOT": root} if configured_root else None)

    def test_a_second_collection_on_another_build_is_refused_before_it_resolves(self) -> None:
        """A roster drawn only from the second collection still meets the bundle's build (review round 2)."""
        from test_declared_resolver import PRIOR_COMMIT, _prior_install

        launcher = _prior_install(self.fixture.root / "another-install", version="9.9.9")
        _edit_config(self.legacy_config, lambda d: d.update(resolver={"executable": str(launcher),
                                                                      "commit": PRIOR_COMMIT}))
        result = _run_cli_subprocess(
            self.fixture, "--increment", "--reason", "second collection only", "--selection",
            str(self.selection(["ieu-a-1"])), "--collection-config", str(self.legacy_config), resolver="opengwasdb",
            extra_env={"FAKE_RESOLVER_VERSION": "9.9.9", "FAKE_RESOLVER_GIT_HASH": PRIOR_COMMIT})
        self.assertRefused(result, f"'{LEGACY}': {STORE_ID}'s bundle was resolved by opengwasdb ")
        self.assertIn("resolves with opengwasdb 9.9.9", result.stderr)
        self.assertFalse((self.fixture.resolution_root / LEGACY / "checkpoint").exists())

    def test_emit_from_a_rendered_increment_is_held_to_the_stores_receipt(self) -> None:
        """``emit --increment --from`` passes the check generation does: by receipt, not by config."""
        ids = (*self.ADDED, "ieu-a-1")
        for stage in ("resolve", "render"):
            made = self.shared(ids, "--stage", stage)
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        rendered = self.fixture.work_root / STORE_ID / "increment" / "bundle"
        path = rendered / "increment.yaml"
        declaration = yaml.safe_load(path.read_text(encoding="utf-8"))
        source = declaration["source_snapshot"]["sources"][0]
        forged, sha256 = self.forged(Path(source["resolver_receipt"]))
        source.update(resolver_receipt=str(forged), resolver_receipt_sha256=sha256)
        path.write_text(yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8")
        emitted = self.emit_from(rendered, ids)
        self.assertEqual(emitted.returncode, 1, emitted.stdout + emitted.stderr)
        for fragment in ("the receipt of gwas-catalog-ssf was resolved under other settings than the Store "
                         "(--tau 0.4 (the Store: 0.5))",
                         "the receipt of gwas-catalog-ssf admits otherwise than the Store: gates is"):
            self.assertIn(fragment, emitted.stderr)
        self.assertFalse((self.bundle_dir / "increments").exists())
        # A receipt whose bytes are not the ones recorded is no record at all.
        source.update(resolver_receipt=str(forged), resolver_receipt_sha256="0" * 64)
        path.write_text(yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8")
        emitted = self.emit_from(rendered, ids)
        self.assertIn(f"{forged} holds other bytes than its recorded sha256 {'0' * 64}", emitted.stderr)

    def test_bundle_check_holds_an_open_increment_to_the_stores_receipt(self) -> None:
        result = self.shared((*self.ADDED, "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        from manifest_generation import generation_rules

        def bundle_check() -> list[str]:
            """What ``bundle-check`` reports: the contract and Manifest Generation's rules."""
            loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
            return list(generation_rules.check_with_contract(loaded, registry_root=self.fixture.registry_root))

        self.assertEqual(bundle_check(), [])
        path = self.increment_dir() / "increment.yaml"
        original = path.read_text(encoding="utf-8")
        declaration = yaml.safe_load(original)
        source = declaration["source_snapshot"]["sources"][1]
        forged, sha256 = self.forged(Path(source["resolver_receipt"]))
        source.update(resolver_receipt=str(forged), resolver_receipt_sha256=sha256)
        path.write_text(yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8")
        found = bundle_check()
        self.assertTrue(any(f"the receipt of {LEGACY} was resolved under other settings than the Store" in e
                            for e in found), found)
        # A build review the receipts do not need is refused too.
        declaration = yaml.safe_load(original)
        declaration["resolver"]["build_review"] = {"recorded": "2026-12-27"}
        path.write_text(yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8")
        found = bundle_check()
        self.assertTrue(any("declares a resolver.build_review, but no receipt behind it moves the build" in e
                            for e in found), found)

    def test_the_stores_receipt_is_read_by_its_recorded_bytes_not_its_path(self) -> None:
        """A later ``--stage resolve`` rewrites the Work Root's receipt; the copy kept by content stands (round 2)."""
        release_path = self.bundle_dir / "release.yaml"
        release = yaml.safe_load(release_path.read_text(encoding="utf-8"))
        kept = Path(release["source_snapshot"]["resolver_receipt"])
        self.assertEqual(kept.parent, self.fixture.resolution_root / "gwas-catalog-ssf" / "evidence")
        # As OGS-00011's does: the release names the Work Root's file, which a later resolve rewrites.
        release["source_snapshot"]["resolver_receipt"] = str(self.receipt)
        release_path.write_text(yaml.safe_dump(release, sort_keys=False), encoding="utf-8")
        forged, _ = self.forged(self.receipt)
        self.receipt.write_bytes(forged.read_bytes())
        result = self.shared((*self.ADDED, "ieu-a-1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        shutil.rmtree(self.bundle_dir / "increments")
        kept.unlink()
        self.assertRefused(self.shared((*self.ADDED, "ieu-a-1")),
                           f"the bundle's resolver receipt: {self.receipt} holds other bytes than its recorded sha256")

    def test_a_saved_render_is_refused_once_the_owner_has_changed_a_decision_its_rows_carry(self) -> None:
        """A reviewed exclusion added after a render refuses that render at emit and at bundle-check (#643 review).

        The fresh render excluded ieu-a-1; standalone ``emit --increment --from`` used to accept the
        untouched earlier one with ieu-a-1 admitted, and ``bundle-check`` passed it.
        """
        from manifest_generation import generation_rules

        ids = (*self.ADDED, "ieu-a-1")
        for stage in ("resolve", "render"):
            made = self.shared(ids, "--stage", stage)
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        rendered = self.fixture.work_root / STORE_ID / "increment" / "bundle"
        stale = self.fixture.root / "stale-render"
        shutil.copytree(rendered, stale)
        decisions = self.legacy_config.with_name("reviewed-exclusions.tsv")
        decisions.write_text("analysis_id\tsource\treason\nieu-a-1\towner decision\tjoint test\n", encoding="utf-8")
        _edit_config(self.legacy_config,
                     lambda d: d["release_policy"].update(reviewed_exclusions=str(decisions)))
        for stage in ("resolve", "render"):
            made = self.shared(ids, "--stage", stage)
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        fresh = {r["analysis_id"]: r["exclude_from_build"] for r in _read_tsv(rendered / "analyses.tsv")}
        self.assertEqual(fresh["ieu-a-1"], "true")

        emitted = self.emit_from(stale, ids)
        self.assertEqual(emitted.returncode, 1, emitted.stdout + emitted.stderr)
        self.assertIn("row 'ieu-a-1' was rendered under release_policy.reviewed_exclusions None", emitted.stderr)
        self.assertIn("render it again", emitted.stderr)
        self.assertFalse((self.bundle_dir / "increments").exists())

        # The fresh render is accepted, and bundle-check holds it to the tables while it is open.
        emitted = self.emit_from(rendered, ids)
        self.assertEqual(emitted.returncode, 0, emitted.stdout + emitted.stderr)

        def bundle_check() -> list[str]:
            loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
            return list(generation_rules.check_with_contract(
                loaded, registry_root=self.fixture.registry_root, resolution_root=self.fixture.resolution_root))

        self.assertEqual(bundle_check(), [])
        # Accepted, then the owner withdraws the exclusion: no accepted byte changes, so neither the
        # content digest nor the splice plan sees it (F2 review). bundle-check and publication refuse.
        self.accept()
        decisions.write_text("analysis_id\tsource\treason\n", encoding="utf-8")
        self.assertTrue(any("row 'ieu-a-1' was rendered under release_policy.reviewed_exclusions" in e
                            for e in bundle_check()), bundle_check())
        # CI has no /data: with no resolution root on the host, bundle-check says what it did not run and
        # passes; publication still runs the check (F2 review, round 3).
        from manifest_generation import check_bundles, render_gate

        nowhere = self.fixture.root / "no-resolution-root"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = check_bundles.main(["--registry-root", str(self.fixture.registry_root),
                                       "--resolution-root", str(nowhere)])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn(f"UNCHECKED {STORE_ID}: the resolution root does not exist on this host", out.getvalue())
        self.assertIn("increment 0001's receipts against the Store's", out.getvalue())
        self.assertIn("emit, publish-increment and release run them", out.getvalue())
        from ogstores import paths as paths_module

        artifacts = self.fixture.root / "artifacts"
        artifacts.mkdir(exist_ok=True)
        serving = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.fixture.root.parent)))
        (serving / "artifacts").mkdir()
        (serving / "checkout" / "stores").mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {
            paths_module.SERVING_ARTIFACT_ROOT_ENV: str(serving / "artifacts"),
            paths_module.SERVING_REGISTRY_ROOT_ENV: str(serving / "checkout" / "stores")}))
        roots = ["--artifact-root", str(artifacts), "--registry-root", str(self.fixture.registry_root),
                 "--resolution-root", str(self.fixture.resolution_root)]
        handed: list[list[str]] = []

        def publish(*args: str) -> tuple[int, str]:
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                code = render_gate.main(["publish-increment", STORE_ID, *args, *roots],
                                        hand_over=lambda route, argv: handed.append([route, *argv]) or 0)
            return code, errors.getvalue()

        # `pixi run publish-increment` refuses it, fresh, dry or as a staged retry: nothing reaches the publisher.
        for extra in (("--increment", "1"), ("--dry-run",), ()):
            with self.subTest(extra=extra):
                code, said = publish(*extra)
                self.assertEqual(code, 1, said)
                self.assertIn("a render is stale; nothing was written", said)
                self.assertIn("row 'ieu-a-1' was rendered under release_policy.reviewed_exclusions", said)
        self.assertEqual(handed, [])
        self.assertIn('publish-increment = { cmd = "python3 -m manifest_generation.render_gate publish-increment" }',
                      (REPO_ROOT / "pixi.toml").read_text(encoding="utf-8").splitlines())
        # A publication already swapped into the Store finishes, whatever the tables now say.
        marker = paths_module.publication_marker(STORE_ID, artifacts)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("pending", encoding="utf-8")
        self.assertEqual(publish("--increment", "1"), (0, ""))
        # The build's worker count for the run is the publisher's to check: the gate hands it over unchanged.
        self.assertEqual(publish("--increment", "1", "--build-workers", "32"), (0, ""))
        self.assertEqual(handed.pop()[3:6], ["1", "--build-workers", "32"])
        self.assertEqual(handed, [["publish-increment", STORE_ID, "--increment", "1", *roots[:4]]])
        marker.unlink()
        # The current tables again: handed over with the publisher's own arguments.
        decisions.write_text("analysis_id\tsource\treason\nieu-a-1\towner decision\tjoint test\n", encoding="utf-8")
        self.assertEqual(publish(), (0, ""))
        # A published Increment is history: the table may move on after it.
        path = self.increment_dir() / "increment.yaml"
        declaration = yaml.safe_load(path.read_text(encoding="utf-8"))
        declaration["status"] = "published"
        path.write_text(yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8")
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        self.assertEqual(generation_rules.increment_agreement(loaded, resolution_root=self.fixture.resolution_root),
                         [])
        self.assertEqual(generation_rules.increment_freshness(loaded, 1, resolution_root=self.fixture.resolution_root),
                         [])

    def test_emit_and_bundle_check_find_the_kept_receipt_once_the_work_root_is_gone(self) -> None:
        """Generation, emit and bundle-check read the Store's receipt through one lookup (#643 final review).

        OGS-00011's release names its Work Root's receipt. With that file deleted and its copy kept
        by content in the Resolution Area, generation resolved and rendered, and emit then refused.
        """
        ids = (*self.ADDED, "ieu-a-1")
        release_path = self.bundle_dir / "release.yaml"
        release = yaml.safe_load(release_path.read_text(encoding="utf-8"))
        kept = Path(release["source_snapshot"]["resolver_receipt"])
        self.assertEqual(kept.read_bytes(), self.receipt.read_bytes())
        release["source_snapshot"]["resolver_receipt"] = str(self.receipt)
        release_path.write_text(yaml.safe_dump(release, sort_keys=False), encoding="utf-8")
        self.receipt.unlink()
        for stage in ("resolve", "render"):
            made = self.shared(ids, "--stage", stage)
            self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        # The configured root, as an operator's emit has it: the same areas generation searched.
        emitted = self.emit_from(self.fixture.work_root / STORE_ID / "increment" / "bundle", ids,
                                 configured_root=True)
        self.assertEqual(emitted.returncode, 0, emitted.stdout + emitted.stderr)
        self.assertTrue(kept.is_file())
        self.assertFalse(self.receipt.exists())
        from manifest_generation import generation_rules
        loaded = bundle_module.load(STORE_ID, registry_root=self.fixture.registry_root)
        self.assertEqual(list(generation_rules.check_with_contract(
            loaded, registry_root=self.fixture.registry_root, resolution_root=self.fixture.resolution_root)), [])
        # Elsewhere than the configured root, nothing is found, and that is said.
        found = list(generation_rules.check_with_contract(
            loaded, registry_root=self.fixture.registry_root, resolution_root=self.fixture.root / "elsewhere"))
        self.assertTrue(any("no copy kept by content was found" in e for e in found), found)

    def test_a_store_that_is_not_shared_takes_rows_from_its_own_collection_only(self) -> None:
        """By the collection its rows were resolved for, whatever the config is called (review round 2)."""
        document = yaml.safe_load((self.bundle_dir / "release.yaml").read_text(encoding="utf-8"))
        document.pop("shared_hybrid")
        (self.bundle_dir / "release.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        # The bundle's own config, at the path it was emitted with, now naming another collection.
        _edit_config(self.fixture.config_path, lambda d: (
            d.pop("shared_hybrid"), d["source_collection"].update(source_collection_id=LEGACY)))
        result = _run_cli(self.fixture, "--increment", "--reason", "another collection", "--selection",
                          str(self.selection(self.ADDED)))
        self.assertRefused(result, f"the release config reads Source Collection '{LEGACY}', and the bundle's rows "
                                   "were resolved for 'gwas-catalog-ssf'")

    def test_keeping_an_unassigned_ancestry_is_refused_when_the_bundle_did_not(self) -> None:
        """Two configs that agree with each other do not move the policy the Store pins (review round 2)."""
        outcomes = json.loads(self.fixture.outcomes_path.read_text(encoding="utf-8"))
        outcomes["ieu-a-1"] = {"assigned_ancestry": ""}
        self.fixture.outcomes_path.write_text(json.dumps(outcomes), encoding="utf-8")
        for config in (self.fixture.config_path, self.legacy_config):
            _edit_config(config, lambda d: d["release_policy"].update(keep_unassigned_ancestry_as_warning=True))
        self.assertRefused(self.shared((self.ADDED[0], "ieu-a-1"), "--require-added", "ieu-a-1"),
                           "the release config's shared policy has digest")

    def test_the_first_generation_of_a_public_shared_hybrid_needs_its_collections_terms(self) -> None:
        for status in (None, "unknown"):
            with self.subTest(status=status):
                def terms(d, status=status):
                    if status is None:
                        d["source_collection"].pop("redistribution", None)
                    else:
                        d["source_collection"]["redistribution"] = {**PERMITTED, "status": status}
                _edit_config(self.fixture.config_path, terms)
                other = self.fixture.root / f"first-{status}"
                result = _run_cli(self.fixture, work_root=other / "work", registry_root=other / "stores")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("records no redistribution terms" if status is None
                              else "redistribution terms are 'unknown'", result.stderr)
                self.assertFalse((other / "stores" / STORE_ID).exists())

    def test_the_declaration_prints_for_the_owner(self) -> None:
        result = _run_cli(self.fixture, "--print-shared-declaration")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        printed = yaml.safe_load(result.stdout)
        declared = yaml.safe_load((self.bundle_dir / "release.yaml").read_text(encoding="utf-8"))["shared_hybrid"]
        self.assertEqual(printed, {"shared_hybrid": declared})

    # -- seam 3: one source, as before -------------------------------------------------------

    def test_a_one_source_increment_of_a_shared_hybrid_names_its_collection_and_terms(self) -> None:
        result = _run_cli(self.fixture, "--increment", "--reason", "one source", "--selection",
                          str(self.selection(self.ADDED)))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        declaration = yaml.safe_load((self.increment_dir() / "increment.yaml").read_text(encoding="utf-8"))
        [source] = declaration["source_snapshot"]["sources"]
        self.assertEqual((source["source_collection_id"], source["redistribution"]["status"]),
                         ("gwas-catalog-ssf", "permitted"))

    def test_a_one_source_increment_of_a_store_that_is_not_shared_is_generated_as_before(self) -> None:
        release = self.bundle_dir / "release.yaml"
        document = yaml.safe_load(release.read_text(encoding="utf-8"))
        document.pop("shared_hybrid")
        release.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        _edit_config(self.fixture.config_path, lambda d: d.pop("shared_hybrid"))
        result = _run_cli(self.fixture, "--increment", "--reason", "one source", "--selection",
                          str(self.selection(self.ADDED)))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        declaration = yaml.safe_load((self.increment_dir() / "increment.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("sources", declaration["source_snapshot"])
        self.assertIn("settings_digest", declaration["resolver"])
        self.assertFalse((self.increment_dir() / "sidecars" / increment_module.SOURCE_COLLECTIONS_SIDECAR).exists())

    def test_a_config_that_is_not_shared_adds_nothing_to_its_receipt_contract(self) -> None:
        receipt = json.loads(self.receipt_bytes)
        for key in ("shared_policy_digest", "collection_policy", "redistribution"):
            self.assertNotIn(key, receipt["contract"])
        # Declaring the Store shared changes neither its resolver settings digest nor its routing.
        own = load_candidate_configuration(self.fixture.config_path, REPO_ROOT)
        self.assertEqual(candidate_workflow.release_settings_digest(own), receipt["resolver"]["settings_digest"])


class ShareCoresTests(unittest.TestCase):
    """Collections resolve at once, together on the cores one run would use."""

    def test_cores_follow_each_collections_share_and_never_exceed_the_whole(self) -> None:
        from manifest_generation.generate_candidate import share_cores

        self.assertEqual(share_cores(32, [5, 5]), [16, 16])
        self.assertEqual(share_cores(32, [300, 5]), [31, 1])
        self.assertEqual(share_cores(2, [5, 5, 5]), [1, 1, 1])  # one each, even past the whole
        for cores, sizes in ((7, [3, 4]), (96, [1, 1, 1000]), (1, [9])):
            shares = share_cores(cores, sizes)
            self.assertLessEqual(sum(shares), max(cores, len(sizes)))
            self.assertTrue(all(share >= 1 for share in shares))


class TwinChecksumTests(unittest.TestCase):
    """Emit refuses one file under two ids among an Increment's own rows, as among its bundle's."""

    def test_rows_sharing_a_checksum_under_two_ids_are_named(self) -> None:
        from manifest_generation.emit import _twin_checksums
        table = "analysis_id\tchecksum\nA\tx\nB\ty\nC\tx\n"
        self.assertEqual(_twin_checksums(table), ["A and C"])
        self.assertEqual(_twin_checksums("analysis_id\tchecksum\nA\tx\nB\ty\n"), [])


class MergeTablesTests(unittest.TestCase):
    """Several collections' renders of one table become one, in order (ADR 0046 §2)."""

    def test_rows_are_concatenated_and_indexed_in_order(self) -> None:
        merged = merge_tables(["analysis_index\tanalysis_id\n0\ta\n1\tb\n", "analysis_index\tanalysis_id\n0\tc\n"],
                              "analyses.tsv", renumber=True)
        self.assertEqual(merged, "analysis_index\tanalysis_id\n0\ta\n1\tb\n2\tc\n")

    def test_eaf_source_one_collection_needs_is_blank_for_the_other(self) -> None:
        merged = merge_tables(["analysis_id\nA\n", "analysis_id\teaf_source\nB\treference_panel\n"], "analyses.tsv")
        self.assertEqual(merged, "analysis_id\teaf_source\nA\t\nB\treference_panel\n")

    def test_each_collection_may_bring_its_own_first_use_columns(self) -> None:
        merged = merge_tables(["analysis_id\tmaf_threshold\teaf_source\nA\t0.005\treference_panel\n",
                               "analysis_id\tsample_size_column_exclusion_reason\nB\twrong n\n"], "analyses.tsv")
        self.assertEqual(merged, "analysis_id\tmaf_threshold\tsample_size_column_exclusion_reason\teaf_source\n"
                                 "A\t0.005\t\treference_panel\nB\tNaN\twrong n\t\n")

    def test_other_columns_are_refused(self) -> None:
        with self.assertRaisesRegex(candidate_workflow.CandidateError, "different columns"):
            merge_tables(["analysis_id\tx\nA\t1\n", "analysis_id\ty\nB\t2\n"], "ancestry.tsv")

    def test_1120_rows_merge_in_well_under_a_second(self) -> None:
        columns = 60
        header = "\t".join(["analysis_index", "analysis_id", *(f"c{i}" for i in range(columns))])
        body = lambda start, n: "".join(  # noqa: E731
            "\t".join([str(i), f"A{start + i}", *("value" for _ in range(columns))]) + "\n" for i in range(n))
        started = time.perf_counter()
        merged = merge_tables([header + "\n" + body(0, 600), header + "\n" + body(600, 520)], "analyses.tsv",
                              renumber=True)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertEqual(merged.count("\n"), 1121)


def _resource(base, resource_id: str, kind: str, location: Path, auxiliary: tuple = ()):
    """``base.reference_resources`` with one more declared resource."""
    from manifest_generation.source_inventory import ReferenceResource

    return {**base.reference_resources, resource_id: ReferenceResource(
        resource_id=resource_id, kind=kind, status="available", location=str(location), location_kind="file",
        auxiliary_paths=auxiliary)}


class SharedPolicyCoverageTests(unittest.TestCase):
    """Every admission rule the generator has is pinned when a Store is declared shared (review round 2).

    Each field of a release config is placed: in the shared policy (``shared_policy``, whose
    digest the Store pins), in a collection's own policy (``collection_policy``), or as one
    of the things that are not admission rules. A field added to the release config fails
    here until it is placed, and each shared one is shown to move the digest.
    """

    #: field -> the shared_policy key it moves, and a change to it (base, fixture root -> replace kwargs).
    SHARED = {
        "association_coverage": ("association_coverage", lambda b, r: {"association_coverage": "cis_and_signals"}),
        "access_posture": ("access_posture", lambda b, r: {"access_posture": "controlled"}),
        "build": ("build", lambda b, r: {"build": dataclasses.replace(b.build, layout="dense")}),
        "indexed_subsets": ("indexed_subsets", lambda b, r: {"indexed_subsets": ()}),
        "info_score_threshold": ("defaults.info_score_threshold", lambda b, r: {"info_score_threshold": "0.8"}),
        "maf_threshold": ("defaults.maf_threshold", lambda b, r: {"maf_threshold": "0.01"}),
        "selection_superpopulation": ("release_policy.selection_superpopulation",
                                      lambda b, r: {"selection_superpopulation": "EAS"}),
        "require_maf_filtered": ("release_policy.store_composition.require_maf_filtered",
                                 lambda b, r: {"require_maf_filtered": True}),
        "trust_source_ancestry_without_af": ("release_policy.trust_source_ancestry_without_af",
                                             lambda b, r: {"trust_source_ancestry_without_af": True}),
        "keep_unassigned_ancestry_as_warning": ("release_policy.keep_unassigned_ancestry_as_warning",
                                                lambda b, r: {"keep_unassigned_ancestry_as_warning": True}),
        "maf_filter_exempt_genotyping_technologies": (
            "release_policy.maf_filter_exempt_genotyping_technologies",
            lambda b, r: {"maf_filter_exempt_genotyping_technologies": ("Affymetrix",)}),
        "quality_check_overrides": ("quality_checks",
                                    lambda b, r: {"quality_check_overrides": {"build_eligible_rows": 1000}}),
        "reference_resources": ("trait_ontology_mapping", lambda b, r: {"reference_resources": _resource(
            b, b.trait_ontology_mapping_resource_id, "trait_ontology_mapping", r / "elsewhere")}),
        # The repository declares one ancestry reference: what its id names is pinned by content.
        "ancestry_reference_resource_id": ("resolver --ancestry-reference", lambda b, r: {
            "reference_resources": _resource(
                b, b.ancestry_reference_resource_id, "ancestry_mixture", r / "config.yaml",
                b.reference_resources[b.ancestry_reference_resource_id].auxiliary_paths)}),
        "ancestry_maf_floor": ("resolver --maf-floor", lambda b, r: {"ancestry_maf_floor": 0.02}),
        "ancestry_extraction_panel": ("resolver --extraction-panel",
                                      lambda b, r: {"ancestry_extraction_panel": r / "config.yaml"}),
        "ancestry_gates": ("resolver --tau", lambda b, r: {"ancestry_gates": {**b.ancestry_gates, "tau": 0.4}}),
        "effect_scale": ("effect_scale_validation", lambda b, r: {"effect_scale": {**b.effect_scale, "maf_min": 0.02}}),
        "effect_scale_reference_resources": ("effect_scale_validation.reference_resources", lambda b, r: {
            "effect_scale_reference_resources": (("EUR", b.ancestry_reference_resource_id),)}),
        "trait_ontology_mapping_resource_id": ("trait_ontology_mapping", lambda b, r: {
            "trait_ontology_mapping_resource_id": b.ancestry_reference_resource_id}),
        "region_policy": ("region_policy", lambda b, r: {"region_policy": RegionPolicy(
            region_policy_id="other", association_coverage="cis_and_signals", trans_flank_bp=1,
            significant_p=5e-8, suggestive_p=1e-5, suggestive_lead_min_distance_bp=1, cis_flank_bp=1)}),
        "qc_panel_resource_id": ("region_policy.qc_panel", lambda b, r: {
            "reference_resources": _resource(b, "qc-panel", "qc_panel", r / "config.yaml"),
            "qc_panel_resource_id": "qc-panel"}),
        "column_map_builtin": ("resolver --column-map", lambda b, r: {"column_map_builtin": "gwas-ssf"}),
        "column_map_path": ("resolver --column-map", lambda b, r: {"column_map_builtin": None, "column_map_path": (
            r / "maps" / "fixture-map.toml")}),
        "liftover_chain_resource_id": ("resolver --chain-file", lambda b, r: {
            "reference_resources": _resource(b, "liftover-hg19-to-hg38", "liftover_chain", r / "config.yaml"),
            "liftover_chain_resource_id": "liftover-hg19-to-hg38"}),
        "completion": ("completion", lambda b, r: {"completion": CompletionRecipe(
            reference={"resource_id": "x", "qualification": "q", "activation": "a"}, command="complete-hybrid",
            options={})}),
    }
    #: field -> the collection_policy key that records it: each collection's own, free to differ (ADR 0046 §2).
    COLLECTION = {
        "defaults": "defaults", "method_tiers": "method_tiers", "imputation_score_declarations": "tables",
        "maf_filter_exempt_analyses_path": "tables", "effect_placeholder_exclusions_path": "tables",
        "p_value_tests_path": "tables", "sample_size_column_exclusions_path": "tables",
        "maf_threshold_overrides_path": "tables", "case_count_overrides_path": "tables", "not_imputed_path": "tables",
        "effect_scale_decisions_path": "tables", "hits_decisions_path": "tables", "reviewed_exclusions_path": "tables",
        "direction_checks_path": "tables", "effect_scale_screen_path": "tables",
        "ancestry_admissions_path": "tables", "sample_size_overrides_path": "tables",
        "sample_size_confirmations_path": "tables",
    }
    #: field -> why it is no admission rule.
    NOT_ADMISSION = {
        "path": "where the config is read from",
        "label": "release text", "description": "release text", "notes": "release text", "trial": "release text",
        "indexed_subsets_opt_out": "release text: why a Store declares no Indexed Subset",
        "source_collection_id": "the collection itself, named in each source of the Increment",
        "connectors": "how the collection is read", "inventory_snapshot_id": "the collection's frozen inventory",
        "inventory_directory": "the collection's frozen inventory", "selection": "which of its Analyses are asked for",
        "cores": "run", "min_free_gb": "run", "work_root": "run", "required_resource_ids": "preflight's checklist",
        "resolver": "the build: moves only under a reviewed comparison (ADR 0045 §1)",
        "shared_hybrid": "the declaration itself", "redistribution": "the collection's terms (ADR 0046 §6)",
        "licences_path": "each study's licence, written into its row's license; it admits nothing (#647)",
    }

    def setUp(self) -> None:
        from test_phase_b_candidate import FixtureBuilder
        from test_column_map import _carried_map_bytes

        self._tmp = tempfile.TemporaryDirectory(prefix="shared-policy-coverage-")
        self.fixture = FixtureBuilder(Path(self._tmp.name)).build()
        _edit_config(self.fixture.config_path, _share)
        (self.fixture.root / "maps").mkdir()
        (self.fixture.root / "maps" / "fixture-map.toml").write_bytes(_carried_map_bytes())
        self.base = load_release_config(self.fixture.config_path, REPO_ROOT)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_every_release_config_field_is_placed(self) -> None:
        fields = {field.name for field in dataclasses.fields(self.base)}
        placed = [*self.SHARED, *self.COLLECTION, *self.NOT_ADMISSION]
        self.assertEqual(len(placed), len(set(placed)), "a field is placed twice")
        self.assertEqual(sorted(fields - set(placed)), [], "place each new release config field here")
        self.assertEqual(sorted(set(placed) - fields), [])

    def test_each_shared_field_moves_the_pinned_digest(self) -> None:
        before = candidate_workflow.shared_policy(candidate_workflow.candidate_configuration(self.base, REPO_ROOT))
        for name, (key, change) in self.SHARED.items():
            with self.subTest(field=name):
                changed = dataclasses.replace(self.base, **change(self.base, self.fixture.root))
                after = candidate_workflow.shared_policy(candidate_workflow.candidate_configuration(changed, REPO_ROOT))
                self.assertNotEqual(after.get(key), before.get(key), f"{name} does not move shared_policy[{key!r}]")
                self.assertNotEqual(candidate_workflow._digest(after), candidate_workflow._digest(before))

    def test_each_collection_field_is_recorded_in_its_collections_policy(self) -> None:
        own = candidate_workflow.collection_policy(candidate_workflow.candidate_configuration(self.base, REPO_ROOT))
        for name, key in self.COLLECTION.items():
            with self.subTest(field=name):
                self.assertIn(key, own)
        # A table newer than the published receipts is recorded only where a release names one, so
        # the digest of a collection that names none is unchanged (#647).
        self.assertEqual(set(own["tables"]),
                         set(candidate_workflow.COLLECTION_TABLES) - set(candidate_workflow.RECORDED_WHEN_NAMED))
        table = self.fixture.root / "ancestry-admissions.tsv"
        table.write_text("analysis_id\tsource_sha256\tsource\treason\n", encoding="utf-8")
        overrides = self.fixture.root / "sample-size-overrides.tsv"
        overrides.write_text("analysis_id\tsample_size\tsource\treason\n", encoding="utf-8")
        confirmations = self.fixture.root / "sample-size-confirmations.tsv"
        confirmations.write_text("analysis_id\tsource_sha256\tsource\treason\n", encoding="utf-8")
        named = candidate_workflow.collection_policy(candidate_workflow.candidate_configuration(
            dataclasses.replace(self.base, ancestry_admissions_path=table, sample_size_overrides_path=overrides,
                                sample_size_confirmations_path=confirmations),
            REPO_ROOT))
        self.assertEqual(set(named["tables"]), set(candidate_workflow.COLLECTION_TABLES))


class SharedHybridConfigTests(unittest.TestCase):
    """``shared_hybrid`` and ``source_collection.redistribution`` in the release config schema."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="shared-hybrid-config-")
        from test_phase_b_candidate import FixtureBuilder

        self.fixture = FixtureBuilder(Path(self._tmp.name)).build()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def load(self, edit):
        _edit_config(self.fixture.config_path, edit)
        return load_release_config(self.fixture.config_path, REPO_ROOT)

    def test_a_config_declares_itself_shared_with_its_collections_terms(self) -> None:
        loaded = self.load(_share)
        self.assertTrue(loaded.shared_hybrid)
        self.assertEqual(loaded.redistribution.as_dict(), PERMITTED)

    def test_the_policy_digests_do_not_depend_on_where_the_repository_is_checked_out(self) -> None:
        """A tracked resource or table is recorded by its repository path, so another checkout agrees."""
        import os

        table = REPO_ROOT / "resources/generators/gwas-catalog-eur-hybrid/p-value-tests.tsv"

        def tracked(document: dict) -> None:
            _share(document)
            for resource in document["reference_resources"]:
                if resource["kind"] == "trait_ontology_mapping":
                    resource["location"] = "resources/reference-resources/canonical-trait-mapping-efo"
            document["release_policy"]["p_value_tests"] = "resources/generators/gwas-catalog-eur-hybrid/p-value-tests.tsv"

        _edit_config(self.fixture.config_path, tracked)
        self.assertTrue(table.is_file())
        here = load_candidate_configuration(self.fixture.config_path, REPO_ROOT)
        elsewhere = load_candidate_configuration(self.fixture.config_path, Path(os.path.relpath(REPO_ROOT)))
        self.assertEqual(candidate_workflow.shared_policy_digest(here), candidate_workflow.shared_policy_digest(elsewhere))
        self.assertEqual(candidate_workflow.collection_policy_digest(here),
                         candidate_workflow.collection_policy_digest(elsewhere))
        self.assertEqual(candidate_workflow.collection_policy(here)["tables"]["p_value_tests"]["path"],
                         "resources/generators/gwas-catalog-eur-hybrid/p-value-tests.tsv")

    def test_no_declaration_keeps_the_one_source_rule(self) -> None:
        loaded = load_release_config(self.fixture.config_path, REPO_ROOT)
        self.assertFalse(loaded.shared_hybrid)
        self.assertIsNone(loaded.redistribution)

    def test_refusals(self) -> None:
        original = self.fixture.config_path.read_text(encoding="utf-8")
        cases = (
            (lambda d: d.update(shared_hybrid="yes"), "must be a YAML boolean"),
            (lambda d: (d.update(shared_hybrid=True), d["build"].update(layout="dense")), "only a Hybrid may be shared"),
            (lambda d: (d.update(shared_hybrid=True), d["release_policy"].update(selection_superpopulation="multi-ancestry")),
             "a shared Hybrid has one ancestry, and .*'multi-ancestry'"),
            (lambda d: d["source_collection"].update(redistribution={**PERMITTED, "status": "maybe"}),
             "'maybe' is not one of permitted, refused, unknown"),
            (lambda d: d["source_collection"].update(redistribution={**PERMITTED, "read_on": "last week"}),
             "is not a date"),
            (lambda d: d["source_collection"].update(redistribution={k: v for k, v in PERMITTED.items() if k != "url"}),
             "url"),
        )
        for edit, fragment in cases:
            with self.subTest(fragment=fragment):
                self.fixture.config_path.write_text(original, encoding="utf-8")
                with self.assertRaisesRegex(ReleaseConfigError, fragment):
                    self.load(edit)


LEGACY_CONFIG = REPO_ROOT / "resources/generators/opengwas-legacy-eur-hybrid/release-legacy-eur-hybrid.yaml"
OGS_00011_CONFIG = REPO_ROOT / "resources/generators/gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml"


class LegacyCollectionConfigTests(unittest.TestCase):
    """The legacy OpenGWAS collection's committed config is a source of OGS-00011's shared Hybrid (#647)."""

    #: The top-level keys and ``defaults``/``release_policy`` keys ``shared_policy`` reads.
    SHARED_KEYS = ("association_coverage", "build", "indexed_subsets", "resolver", "reference_resources",
                   "ancestry_assignment", "effect_scale_validation", "trait_ontology_mapping", "quality_checks",
                   "completion", "region_policy")
    SHARED_DEFAULTS = ("maf_threshold", "info_score_threshold")
    SHARED_POLICY = ("selection_superpopulation", "store_composition", "trust_source_ancestry_without_af",
                     "keep_unassigned_ancestry_as_warning", "maf_filter_exempt_genotyping_technologies")

    def test_it_declares_ogs_00011s_shared_settings_word_for_word(self) -> None:
        legacy = yaml.safe_load(LEGACY_CONFIG.read_text(encoding="utf-8"))
        own = yaml.safe_load(OGS_00011_CONFIG.read_text(encoding="utf-8"))
        self.assertIs(legacy["shared_hybrid"], True)
        self.assertEqual(legacy.get("access_posture", "public"), own.get("access_posture", "public"))
        for key in self.SHARED_KEYS:
            self.assertEqual(legacy.get(key), own.get(key), key)
        for key in self.SHARED_DEFAULTS:
            self.assertEqual(legacy["defaults"].get(key), own["defaults"].get(key), key)
        for key in self.SHARED_POLICY:
            self.assertEqual(legacy["release_policy"].get(key), own["release_policy"].get(key), key)

    def test_it_names_none_of_the_gwas_catalogs_tables_and_records_permitted_terms(self) -> None:
        legacy = yaml.safe_load(LEGACY_CONFIG.read_text(encoding="utf-8"))
        tables = [value for value in legacy["release_policy"].values()
                  if isinstance(value, str) and "gwas-catalog-eur-hybrid" in value]
        self.assertEqual(tables, [])
        terms = load_release_config(LEGACY_CONFIG, REPO_ROOT).redistribution
        self.assertEqual(terms.status, "permitted")
        self.assertIn("issuecomment-8130376157", terms.url)

    @unittest.skipUnless(Path("/data/opengwasdb/reference/gnomad-v4-common-hg38-v2/EUR-variants.txt.gz").is_file(),
                         "needs the build host's reference files")
    def test_on_the_build_host_its_shared_policy_is_ogs_00011s(self) -> None:
        def shared(document: dict) -> None:
            document["shared_hybrid"] = True

        with tempfile.TemporaryDirectory(prefix="legacy-config-") as tmp:
            own = Path(tmp) / "release-eur-hybrid-full.yaml"
            own.write_text(OGS_00011_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            _edit_config(own, shared)
            mine = load_candidate_configuration(own, REPO_ROOT)
            theirs = load_candidate_configuration(LEGACY_CONFIG, REPO_ROOT)
            self.assertEqual(candidate_workflow.shared_policy_differences(mine, theirs), [])


class LegacyRefreshTests(unittest.TestCase):
    """`opengwas-legacy refresh`: a snapshot named by its content, swapped in whole (#647 review)."""

    CONFIG = ("source_collection:\n  source_collection_id: opengwas-ieu-ab\n  inventory:\n    snapshot_id: old\n  connectors:\n"
              "    source_metadata_table: /old/table.tsv\n    acquisition_manifest: /old/manifest.tsv\n"
              "release_policy:\n  effect_scale_screen: /old/inputs/effect-scale-screen.tsv\n"
              "  not_imputed: /old/inputs/not-imputed.json\n")

    def setUp(self) -> None:
        from manifest_generation.providers.opengwas.legacy_inputs import INPUTS

        self._tmp = tempfile.TemporaryDirectory(prefix="legacy-refresh-")
        root = Path(self._tmp.name)
        self.origin, self.inputs, self.connectors = root / "origin", root / "inputs", root / "connectors"
        self.config = root / "release.yaml"
        self.config.write_text(self.CONFIG, encoding="utf-8")
        tables = {
            "splice-list.tsv": "analysis_id\tset\tstatus\tnot_imputed\nieu-a-1\tieu\tin\t\nieu-a-2\tieu\tin\t\n",
            "ieu-ab-triage.tsv": "id\treason\tterms_group\tconsortium\n",
            "ieu-ab-legacy-metadata.tsv": "id\tnote\n",
        }
        for name, relative in INPUTS.items():
            (self.origin / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.origin / relative).write_text(tables.get(name, "analysis_id\n"), encoding="utf-8")
        self.freezes: list[str] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def refresh(self, *, fail: bool = False, **options):
        from unittest import mock

        from manifest_generation.providers.opengwas import legacy

        def table(snapshot, out, **_):
            ids = legacy.splice_ids(snapshot)
            out.write_text("source_analysis_id\n" + "".join(f"{i}\n" for i in ids), encoding="utf-8")
            return mock.Mock(rows=[{"source_analysis_id": i} for i in ids], missing={})

        def manifest(snapshot, ids, out, **_):
            out.write_text("source_analysis_id\n" + "".join(f"{i}\n" for i in ids), encoding="utf-8")
            return [], None

        def freeze(release):
            if fail:
                raise RuntimeError("interrupted")
            self.freezes.append(self.config.with_name(".release.yaml").name)
            inventory = Path(self._tmp.name) / "inventories" / f"{release.snapshot_id}.tsv"
            inventory.parent.mkdir(exist_ok=True)
            inventory.write_text("", encoding="utf-8")
            return mock.Mock(inventory_path=inventory)

        with mock.patch.object(legacy, "write_source_metadata_table", table), \
                mock.patch.object(legacy, "write_acquisition_manifest", manifest), \
                mock.patch("manifest_generation.inventory.freeze_release", freeze), \
                mock.patch("manifest_generation.release_config.load_release_config",
                           lambda path, root: mock.Mock(snapshot_id=yaml.safe_load(
                               Path(path).read_text())["source_collection"]["inventory"]["snapshot_id"])):
            return legacy.refresh(self.origin, config=self.config, inputs_root=self.inputs,
                                  connectors_root=self.connectors, hash_cache=None, workers=1, **options)

    def test_a_same_day_change_is_a_new_snapshot_and_the_same_content_the_same_one(self) -> None:
        first = self.refresh()
        self.assertRegex(first["snapshot_id"], r"\Aopengwas-ieu-ab-[0-9a-f]{12}\Z")
        self.assertEqual(self.refresh()["snapshot_id"], first["snapshot_id"])
        splice = self.origin / "splice-list.tsv"
        splice.write_text(splice.read_text(encoding="utf-8").replace("ieu-a-2\tieu\tin", "ieu-a-2\tieu\tout"),
                          encoding="utf-8")
        second = self.refresh()
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["rows"], 1)
        config = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        self.assertEqual(config["source_collection"]["inventory"]["snapshot_id"], second["snapshot_id"])
        self.assertEqual(Path(config["release_policy"]["not_imputed"]).parent, second["inputs"])
        # The inputs copy the config no longer names is gone; the connectors it names stay.
        self.assertEqual([p for p in self.inputs.iterdir()], [second["inputs"]])
        # A screen taken from elsewhere (--screen: the data session has not placed it yet) is the
        # snapshot's, a new snapshot, and recorded with its origin (#647 final refresh).
        screen = Path(self._tmp.name) / "screens" / "effect-scale-screen.tsv"
        screen.parent.mkdir()
        screen.write_text("analysis_id\tn_status\nieu-a-1\tpass\n", encoding="utf-8")
        third = self.refresh(screen=screen)
        self.assertNotEqual(third["snapshot_id"], second["snapshot_id"])
        self.assertEqual((third["inputs"] / "effect-scale-screen.tsv").read_bytes(), screen.read_bytes())
        record = yaml.safe_load((third["inputs"] / "inputs.meta.yaml").read_text(encoding="utf-8"))
        self.assertEqual(record["files"]["effect-scale-screen.tsv"]["origin"], str(screen))
        self.assertTrue((self.connectors / first["snapshot_id"]).is_dir())

    def test_a_second_collection_is_named_by_its_own_config_and_leaves_the_firsts_inventory(self) -> None:
        # OGS-00032's legacy studies: the same command, another config (#647).
        from manifest_generation.providers.opengwas.legacy_inputs import LegacyInputError

        first = self.refresh()
        self.config = self.config.parent / "eas" / "release-eas.yaml"
        self.config.parent.mkdir()
        self.config.write_text(self.CONFIG.replace("opengwas-ieu-ab", "opengwas-ieu-ab-eas"), encoding="utf-8")
        own = self.config, self.inputs
        self.inputs = self.inputs.with_name("inputs-eas")
        (self.origin / "splice-list.tsv").write_text(
            "analysis_id\tset\tstatus\tnot_imputed\nbbj-a-1\tbbj\tin\t\nGCST1\tebi\tin\t\n", encoding="utf-8")
        # Any `ieu` or `bbj` study would be taken, so the origin must say whose it is.
        with self.assertRaisesRegex(LegacyInputError, "names no Source Collection"):
            self.refresh()
        (self.origin / "source-collection").write_text("opengwas-ieu-ab-eas\n", encoding="utf-8")
        second = self.refresh()
        self.assertRegex(second["snapshot_id"], r"\Aopengwas-ieu-ab-eas-[0-9a-f]{12}\Z")
        self.assertEqual((second["rows"], second["table"].name), (1, "opengwas-ieu-ab-eas.source-metadata.tsv"))
        self.assertTrue(first["inventory"].is_file())
        self.assertTrue(second["inventory"].is_file())
        # The first id begins the second's, and a changed first prunes only its own.
        self.config, self.inputs = own[0].parents[1] / "release.yaml", own[1].with_name("inputs")
        with self.assertRaisesRegex(LegacyInputError, "names opengwas-ieu-ab-eas in source-collection"):
            self.refresh()
        (self.origin / "source-collection").unlink()
        # A collection's id may be another's with its digest and more: only whole file names are its own.
        longer = first["inventory"].with_name(f"{first['snapshot_id']}.eas-abcdef123456.tsv")
        longer.write_text("", encoding="utf-8")
        third = self.refresh()
        self.assertNotEqual(third["snapshot_id"], first["snapshot_id"])
        self.assertFalse(first["inventory"].is_file())
        self.assertTrue(second["inventory"].is_file())
        self.assertTrue(longer.is_file())
        # Two collections' configs in one folder would share, and prune, one `inputs/`.
        for name in ("release-other.yaml", "release-other.yml"):
            other = self.config.with_name(name)
            other.write_text(self.CONFIG, encoding="utf-8")
            with self.assertRaisesRegex(LegacyInputError, "two release configs in one folder"):
                self.refresh()
            other.unlink()

    def test_a_refresh_removes_the_copy_its_config_named_and_no_other(self) -> None:
        first = self.refresh()
        other = first["inputs"].with_name("another-collections")
        other.mkdir()
        splice = self.origin / "splice-list.tsv"
        splice.write_text(splice.read_text(encoding="utf-8").replace("ieu-a-2\tieu\tin", "ieu-a-2\tieu\tout"),
                          encoding="utf-8")
        second = self.refresh()
        self.assertNotEqual(second["inputs"], first["inputs"])
        self.assertEqual((first["inputs"].is_dir(), other.is_dir()), (False, True))

    def test_an_interrupted_refresh_leaves_the_old_set_intact(self) -> None:
        first = self.refresh()
        before = self.config.read_text(encoding="utf-8")
        splice = self.origin / "splice-list.tsv"
        splice.write_text(splice.read_text(encoding="utf-8").replace("ieu-a-2\tieu\tin", "ieu-a-2\tieu\tout"),
                          encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.refresh(fail=True)
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)
        self.assertTrue(first["inputs"].is_dir())
        self.assertTrue((self.connectors / first["snapshot_id"]).is_dir())
        self.assertEqual(sorted(p.name for p in self.config.parent.iterdir() if p.name.startswith(".")), [])
        self.assertEqual(sorted(p.name for p in self.connectors.iterdir() if p.name.startswith(".")), [])


class LegacyReviewedRowsTests(unittest.TestCase):
    """`opengwas-legacy place-reviewed`: the data session's reviewed rows placed beside the config (#647)."""

    SCALE = ("analysis_id\tscale\trepair\tn_cases\tn_controls\tsource\treason\n"
             "ieu-a-1\tsd\tse_from_p\t\t\towner's decision, 27 December 2026 (#643)\trounded SEs\n")
    SCREEN = "analysis_id\tdeclared_scale\tstatus\nieu-a-1\tsd\tpass\n"
    MARKER = "  # has placed them.\n"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="legacy-reviewed-")
        self.origin = Path(self._tmp.name) / "reviewed"
        self.generator = Path(self._tmp.name) / "generator"
        self.origin.mkdir()
        self.generator.mkdir()
        self.config = self.generator / "release.yaml"
        self.config.write_text("release_policy:\n" + self.MARKER, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def place(self, ids=("ieu-a-1",), screen=({"analysis_id": "ieu-a-1", "declared_scale": "sd", "status": "pass"},)):
        from manifest_generation.providers.opengwas.legacy_inputs import place_reviewed_rows

        return place_reviewed_rows(self.origin, self.generator, ids, screen=screen, config=self.config)

    def refused(self, *fragments: str) -> None:
        from manifest_generation.providers.opengwas.legacy_inputs import LegacyInputError

        with self.assertRaises(LegacyInputError) as caught:
            self.place()
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))
        self.assertEqual(sorted(path.name for path in self.generator.iterdir()), ["release.yaml"])

    def test_a_checked_table_is_copied_named_in_the_config_and_recorded(self) -> None:
        (self.origin / "effect-scale-decisions.tsv").write_text(self.SCALE, encoding="utf-8")
        (self.origin / "effect-scale-screen.tsv").write_text(self.SCREEN, encoding="utf-8")
        record = self.place()
        self.assertEqual(list(record["tables"]), ["effect-scale-decisions.tsv"])
        self.assertFalse(record["checked_not_placed"][str(self.origin / "effect-scale-screen.tsv")]["placed"])
        self.assertEqual((self.generator / "effect-scale-decisions.tsv").read_text(encoding="utf-8"), self.SCALE)
        self.assertIn(f"  effect_scale_decisions: {self.generator.resolve()}/effect-scale-decisions.tsv\n",
                      self.config.read_text(encoding="utf-8"))
        self.place()  # placing again names it once
        self.assertEqual(self.config.read_text(encoding="utf-8").count("effect_scale_decisions:"), 1)
        # A later folder's rows that say a study is already per SD (#647) carry the optional columns; the
        # placed table carries them for every row, blank where a folder had none.
        later = Path(self._tmp.name) / "already-per-sd"
        later.mkdir()
        (later / "effect-scale-decisions.tsv").write_text(
            "analysis_id\tscale\trepair\tn_cases\tn_controls\tsource\treason\toriginal_sd_method\timplied_sd\n"
            "ieu-a-2\tsd\t\t\t\tPMID 25673413\tinverse-normal residuals\tdeclared_standardised\t1.52\n", encoding="utf-8")
        from manifest_generation.providers.opengwas.legacy_inputs import place_reviewed_rows

        place_reviewed_rows([self.origin, later], self.generator, ("ieu-a-1", "ieu-a-2"), config=self.config,
                            screen=({"analysis_id": "ieu-a-1", "declared_scale": "sd", "status": "pass"},))
        self.assertEqual((self.generator / "effect-scale-decisions.tsv").read_text(encoding="utf-8"),
                         "analysis_id\tscale\trepair\tn_cases\tn_controls\tsource\treason\toriginal_sd_method\timplied_sd\n"
                         "ieu-a-1\tsd\tse_from_p\t\t\towner's decision, 27 December 2026 (#643)\trounded SEs\t\t\n"
                         "ieu-a-2\tsd\t\t\t\tPMID 25673413\tinverse-normal residuals\tdeclared_standardised\t1.52\n")

    def test_other_columns_a_wrong_checksum_or_a_study_off_the_list_copies_nothing(self) -> None:
        (self.origin / "effect-scale-decisions.tsv").write_text(self.SCALE.replace("\treason", "\twhy"), encoding="utf-8")
        self.refused("effect-scale-decisions.tsv has columns")
        (self.origin / "effect-scale-decisions.tsv").write_text(self.SCALE.replace("ieu-a-1", "ieu-a-2"), encoding="utf-8")
        self.refused("names Analyses the splice list does not take: ieu-a-2")
        (self.origin / "effect-scale-decisions.tsv").write_text(self.SCALE, encoding="utf-8")
        (self.origin / "SHA256SUMS").write_text(f"{'0' * 64}  effect-scale-decisions.tsv\n", encoding="utf-8")
        self.refused("not the file named by SHA256SUMS")

    def test_the_sample_size_tables_are_placed_and_named_like_any_other(self) -> None:
        """A wrong recorded total, or a file whose own n is wrong (#647 sample sizes)."""
        overrides = ("analysis_id\tsample_size\tsource\treason\n"
                     "ieu-a-1\t13150\towner, 28 December 2026 (#647)\tthe file counts MZ pairs\n")
        exclusions = "analysis_id\treason\nieu-a-1\tits n column is not this study's\n"
        (self.origin / "sample-size-overrides.tsv").write_text(overrides, encoding="utf-8")
        (self.origin / "sample-size-column-exclusions.tsv").write_text(exclusions, encoding="utf-8")
        # Looked at, and both are right: settles a flag for those bytes, changes no number (#647 review).
        (self.origin / "sample-size-confirmations.tsv").write_text(
            f"analysis_id\tsource_sha256\tsource\treason\nieu-a-1\t{'a' * 64}\towner\tboth right\n", encoding="utf-8")
        record = self.place()
        self.assertEqual(sorted(record["tables"]), ["sample-size-column-exclusions.tsv",
                                                    "sample-size-confirmations.tsv", "sample-size-overrides.tsv"])
        text = self.config.read_text(encoding="utf-8")
        self.assertIn("  sample_size_overrides: ", text)
        self.assertIn("  sample_size_column_exclusions: ", text)
        self.assertIn("  sample_size_confirmations: ", text)
        for placed in self.generator.iterdir():
            if placed.name != "release.yaml":
                placed.unlink()
        (self.origin / "sample-size-overrides.tsv").write_text(overrides.replace("13150", "13150.5"), encoding="utf-8")
        self.refused("sample_size must be a positive whole number")

    def test_the_data_sessions_aliases_and_pmids_are_named_and_left_and_any_other_table_refused(self) -> None:
        """aliases.tsv is not this collection's; pmids.tsv is read through the snapshot (#647 fix round 2)."""
        (self.origin / "effect-scale-decisions.tsv").write_text(self.SCALE, encoding="utf-8")
        (self.origin / "aliases.tsv").write_text("legacy_id\toutcome\nieu-a-9\tsuccessor\n", encoding="utf-8")
        (self.origin / "pmids.tsv").write_text("analysis_id\tpmid\nieu-a-1\t1\n", encoding="utf-8")
        record = self.place()
        self.assertEqual(list(record["tables"]), ["effect-scale-decisions.tsv"])
        left = record["checked_not_placed"]
        self.assertEqual({Path(p).name: (v["placed"], "not read here" in v["why"] or "snapshot" in v["why"])
                          for p, v in left.items()}, {"aliases.tsv": (False, True), "pmids.tsv": (False, True)})
        self.assertEqual(sorted(p.name for p in self.generator.iterdir()),
                         ["effect-scale-decisions.tsv", "release.yaml", "reviewed-rows.meta.yaml"])
        (self.origin / "renames.tsv").write_text("analysis_id\nieu-a-1\n", encoding="utf-8")
        with self.assertRaisesRegex(Exception, "renames.tsv is not a reviewed table this collection reads"):
            self.place()

    def test_a_screen_copy_that_disagrees_with_the_snapshot_asks_for_a_new_snapshot(self) -> None:
        (self.origin / "effect-scale-decisions.tsv").write_text(self.SCALE, encoding="utf-8")
        (self.origin / "effect-scale-screen.tsv").write_text(self.SCREEN.replace("pass", "hold"), encoding="utf-8")
        self.refused("disagrees with the snapshot's screen for ieu-a-1", "refresh the snapshot first")
        # A snapshot that took its screen from elsewhere (refresh --screen) does not read this copy: it
        # is left and recorded as left, naming where the snapshot's came from (#647 final refresh).
        from manifest_generation.providers.opengwas.legacy_inputs import place_reviewed_rows

        elsewhere = "/data/screens/legacy/effect-scale-screen.tsv"
        record = place_reviewed_rows(self.origin, self.generator, ("ieu-a-1",), config=self.config,
                                     screen=({"analysis_id": "ieu-a-1", "declared_scale": "sd", "status": "pass"},),
                                     screen_origin=elsewhere)
        self.assertEqual(list(record["tables"]), ["effect-scale-decisions.tsv"])
        left = record["checked_not_placed"][str(self.origin / "effect-scale-screen.tsv")]
        self.assertFalse(left["placed"])
        self.assertIn(elsewhere, left["why"])


class LegacySpliceTablesTests(unittest.TestCase):
    """`opengwas-legacy splice-tables`: the splice's three tables, every reason read from a record (#647)."""

    RELEASE = ("notes: |\n  Four acquired joiners are excluded as no_build_eligible_rows. GCST4 writes no allele\n"
               "  frequency, so no row meets the MAF floor. Nothing else.\n")

    def setUp(self) -> None:
        from manifest_generation.p_value_tests import EffectScaleDecision, ReviewedValue

        self._tmp = tempfile.TemporaryDirectory(prefix="splice-tables-")
        self.root = Path(self._tmp.name)
        self.panel, self.repaired = self.root / "panel-frequency", self.root / "repaired"
        self.panel.mkdir()
        self.repaired.mkdir()
        for analysis_id, source in (("GCST1", "OGL-00007"), ("GCST2", "OGL-00007"), ("GCST3", "source:af"),
                                    ("GCST4", "OGL-00007")):
            (self.panel / f"{analysis_id}.frequency.json").write_text(json.dumps(
                {"frequency_source": source, "panel_id": "OGL-00007", "output_sha256": f"{analysis_id}-sha"}))
        (self.repaired / "GCST2.repair.json").write_text(json.dumps(
            {"repair": "reverse_effects", "source_file": str(self.panel / "GCST2.h.tsv.gz")}))
        listed = {"GCST2": self.repaired / "GCST2.h.tsv.gz"}
        self.splice = [{"analysis_id": a, "status": status, "source_file": str(listed.get(a, self.panel / f"{a}.h.tsv.gz"))}
                       for a, status in (("ieu-a-1", "in"), ("GCST1", "in"), ("GCST2", "in"), ("GCST3", "in"),
                                         ("GCST4", "in"), ("GCST5", "out"))]
        no_rows = "excluded: no_build_eligible_rows: resolver found no row (rows_read=9, canonical_rows_retained=0)"
        admitted = {"exclude_from_build": "", "inclusion_reason": "", "maf_threshold": "0.005",
                    "stored_effect_scale": "sd", "original_sd": "0.6", "n_cases": "", "n_controls": "",
                    "checksum": "old"}
        self.bundle = {a: {"exclude_from_build": "true", "inclusion_reason": no_rows}
                       for a in ("GCST1", "GCST2", "GCST3", "GCST4", "GCST5")}
        self.bundle |= {a: dict(admitted) for a in ("GCST7", "GCST8", "GCST9")}
        decision = lambda scale, repair, reason, source="owner review, 27 December 2026 (#643)", cases="", controls="": \
            EffectScaleDecision(scale, repair, cases, controls, source, reason)
        self.decisions = {
            "GCST2": decision("sd", "reverse_effects", "effects reversed"),
            "GCST7": decision("log_hazard", "", "rebuild from the same source: too large to store", cases="890",
                              controls="591"),
            "GCST8": decision("sd", "", "rebuild:original: METAL fixed-effect IVW"),
            "GCST9": decision("sd", "se_from_p", "rebuild:se_from_p: rounded SEs",
                              source="owner's decision (#643): copies of significant variants only (#652)"),
        }
        self.floors = {"GCST8": ReviewedValue("0.01", "an observed floor of 1% (owner's decision, #643)")}
        self.history = [dict(self.bundle), dict(self.bundle)]
        self.manifest = {"GCST7": "old", "GCST8": "old", "GCST9": "new"}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def derive(self, **changes):
        from manifest_generation.providers.opengwas import splice_tables

        options = {"history": self.history, "manifest_sha256": self.manifest} | changes
        return splice_tables.derive(self.splice, self.bundle, self.RELEASE, self.decisions, self.floors, {}, **options)

    def test_each_study_is_placed_and_each_reason_is_read_from_its_record(self) -> None:
        tables = self.derive()
        self.assertEqual(tables.roster, ["ieu-a-1", "GCST1", "GCST2", "GCST3", "GCST4", "GCST7", "GCST8", "GCST9"])
        self.assertEqual(tables.additions, 1)
        readmissions = {r["analysis_id"]: r for r in tables.readmissions}
        self.assertEqual(list(readmissions), ["GCST1", "GCST2", "GCST3", "GCST4"])
        self.assertEqual(readmissions["GCST1"]["changed"], "its missing allele frequencies are the EUR LD panel OGL-00007's")
        self.assertIn(f"frequency record {self.panel / 'GCST1.frequency.json'} (output sha256 GCST1-sha)",
                      readmissions["GCST1"]["evidence"])
        self.assertIn("(#640)", readmissions["GCST1"]["evidence"])
        # A repaired copy: its frequency record is the one beside the file its repair record names.
        self.assertEqual(readmissions["GCST2"]["changed"], "its missing allele frequencies are the EUR LD panel "
                         "OGL-00007's; its source repaired by reverse_effects")
        self.assertIn("effect-scale decision: reverse_effects (owner review, 27 December 2026 (#643))",
                      readmissions["GCST2"]["evidence"])
        self.assertEqual(readmissions["GCST3"]["changed"], "its allele frequencies are read from its own `af` column")
        self.assertNotIn("#640", readmissions["GCST3"]["evidence"])
        self.assertEqual([a for a, r in readmissions.items() if r["never_admitted"]], ["GCST4"])
        self.assertIn("“GCST4 writes no allele frequency, so no row meets the MAF floor.”",
                      readmissions["GCST4"]["never_admitted"])
        self.assertIn("each of the 2 committed revisions", readmissions["GCST4"]["never_admitted"])
        replacements = {r["analysis_id"]: r for r in tables.replacements}
        self.assertEqual(replacements["GCST9"], {
            "analysis_id": "GCST9", "fault": "rebuild:se_from_p: rounded SEs", "repaired": "checksum",
            "issue": "https://github.com/opengwas/opengwasdb-stores/issues/643", "filter_evidence": "",
            "maf_threshold": ""})
        self.assertEqual(replacements["GCST7"]["repaired"], "stored_effect_scale,n_cases,n_controls")
        self.assertEqual((replacements["GCST8"]["repaired"], replacements["GCST8"]["maf_threshold"]), ("", "0.01"))
        self.assertEqual(replacements["GCST8"]["filter_evidence"], "an observed floor of 1% (owner's decision, #643)")

    def test_resolved_rows_give_repaired_exactly(self) -> None:
        resolved = {a: dict(self.bundle[a]) for a in ("GCST7", "GCST8", "GCST9")}
        resolved["GCST8"]["original_sd"] = "0.7"
        resolved["GCST9"] |= {"checksum": "new", "original_sd": "0.5"}
        resolved["GCST7"] |= {"stored_effect_scale": "log_hazard", "original_effect_scale": "log_hazard",
                              "original_sd": "", "n_cases": "890", "n_controls": "591"}
        replacements = {r["analysis_id"]: r["repaired"] for r in self.derive(resolved=resolved).replacements}
        self.assertEqual(replacements, {
            "GCST7": "original_effect_scale,original_sd,stored_effect_scale,n_cases,n_controls",
            "GCST8": "original_sd", "GCST9": "checksum,original_sd"})
        del resolved["GCST9"]
        with self.assertRaisesRegex(ValueError, "GCST9: the resolved rows hold no admitted row.*--only"):
            self.derive(resolved=resolved)
        # A narrowed run resolves only its own studies: the full inputs, kept to them (#647).
        narrowed = self.derive(resolved=resolved, only={"GCST2", "GCST7", "GCST8"})
        self.assertEqual(narrowed.roster, ["GCST2", "GCST7", "GCST8"])
        self.assertEqual([r["analysis_id"] for r in narrowed.readmissions], ["GCST2"])
        self.assertEqual({r["analysis_id"]: r["repaired"] for r in narrowed.replacements}, {
            "GCST7": "original_effect_scale,original_sd,stored_effect_scale,n_cases,n_controls", "GCST8": "original_sd"})
        self.assertEqual(narrowed.additions, 0)
        with self.assertRaisesRegex(ValueError, "GCST5: named in --only, but the splice does not take it"):
            self.derive(only={"GCST7", "GCST5"})

    def test_the_first_pass_needs_no_manifest_and_gives_the_replacements_ids(self) -> None:
        tables = self.derive(manifest_sha256=None)
        self.assertEqual([r["analysis_id"] for r in tables.replacements], ["GCST7", "GCST8", "GCST9"])
        del self.manifest["GCST9"]
        with self.assertRaisesRegex(ValueError, "GCST9: the Acquisition Manifest names no file for it"):
            self.derive()

    def test_every_study_it_cannot_place_is_named_at_once_and_nothing_is_written(self) -> None:
        from manifest_generation.providers.opengwas import splice_tables

        self.bundle["ieu-a-1"] = {"exclude_from_build": "", "inclusion_reason": ""}  # listed, but admitted
        self.bundle["GCST1"]["inclusion_reason"] = "excluded: ancestry_not_eur"
        (self.panel / "GCST3.frequency.json").unlink()
        self.history[0]["GCST4"] = {"exclude_from_build": ""}  # admitted once: a removal
        self.decisions["GCST6"] = self.decisions["GCST8"]  # a rebuild of a row the Store does not hold
        del self.floors["GCST8"]  # nothing the records show changes: known only once resolved
        self.decisions["GCST9"] = dataclasses.replace(self.decisions["GCST9"], source="owner review")
        with self.assertRaises(splice_tables.SpliceTablesError) as caught:
            self.derive()
        message = str(caught.exception)
        for fragment in ("ieu-a-1: listed, but OGS-00011 admits it", "GCST1: excluded as 'excluded: ancestry_not_eur'",
                         "GCST3: no frequency record", "GCST4: release.yaml names it, and 1 committed revision",
                         "GCST6: its decision rebuilds it, but OGS-00011 does not admit it",
                         "known only once resolved: GCST8", "derive from the full Acquisition Manifest",
                         "GCST9: its decision's source 'owner review' cites no issue"):
            self.assertIn(fragment, message)
        with self.assertRaisesRegex(splice_tables.SpliceTablesError, "GCST4: release.yaml names it, and with no "
                                    "committed history"):
            self.derive(history=[])
        out = self.root / "out"
        self.assertFalse(out.exists())

    def test_the_history_is_every_committed_revision_and_the_tables_are_written(self) -> None:
        import subprocess

        from manifest_generation.providers.opengwas import splice_tables

        repo = self.root / "registry"
        analyses = repo / "stores" / "OGS-X" / "analyses.tsv"
        analyses.parent.mkdir(parents=True)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for flag in ("true", ""):
            analyses.write_text(f"analysis_id\texclude_from_build\nGCST4\t{flag}\n", encoding="utf-8")
            subprocess.run([*git, "add", "-A"], check=True)
            subprocess.run([*git, "commit", "-qm", "x"], check=True)
        history = splice_tables.analyses_history(analyses)
        self.assertEqual([rows["GCST4"]["exclude_from_build"] for rows in history], ["true", ""])
        self.assertEqual(splice_tables.analyses_history(self.root / "elsewhere" / "analyses.tsv"), [])
        written = splice_tables.write(self.derive(), self.root / "out")
        self.assertEqual(sorted(written), ["readmissions.tsv", "replacements.tsv", "roster.tsv"])
        header, *rows = (self.root / "out" / "replacements.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(header.split("\t"), list(splice_tables.REPLACEMENT_COLUMNS))
        self.assertEqual(len(rows), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
