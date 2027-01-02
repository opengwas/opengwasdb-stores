#!/usr/bin/env python3
"""The release config: one schema for every Store Release Manifest Generation runs (#287).

A release config is the one connector file written per Store Release (ADR 0036):
identity, the Source Collection and its connector files or frozen inventory, the
Selection, the Build Recipe shape, Quality Check overrides, Reference Resources
(the Canonical Trait Mapping Table among them) and the collection-wide defaults.
Loading is a gate: an unknown key at any level, a missing required field and the
legacy Selection grammar are refused, never ignored.

Run from the repository root:
    python3 tests/release-config/test_release_config.py
"""

from __future__ import annotations

import copy
import csv
import functools
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable

import yaml

from manifest_generation.release_config import (
    RELEASE_CONFIG_VERSION,
    ReleaseConfigError,
    load_release_config,
)
from manifest_generation.selection import SelectionError
from manifest_generation.source_inventory import frozen_for_release_problems, read_inventory, sha256_file
from ogstores import record_files

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Work-root prefixes a shipped snapshot may name, each with the ticket and the
#: reason: a `/data/opengwasdb/work` directory is disposable unless a built
#: release already binds it, and then it is named where it is kept (#300).
DURABLE_WORK_ROOTS: dict[str, str] = {
    # The dbGaP MVP's metadata refresh. OGS-00012..16's accepted
    # `analyses.tsv` name its `gwas-ssf` mirror as `source_file`, and the
    # Resolution Records' fingerprints name the same paths, so a regenerated
    # MVP Selection must freeze them where they are (#290). #292 part 2 reads
    # dbGaP's own raw GIA files instead and retires this entry.
    "/data/opengwasdb/work/epic232/220/metadata-refresh-parent-baf141c-20261013T123913Z/": (
        "#290 the accepted dbGaP MVP bundles' metadata refresh"
    ),
}


def minimal_config(root: Path) -> dict[str, Any]:
    """The smallest valid release config, with every path under ``root``."""
    (root / "reference").mkdir(exist_ok=True)
    return {
        "release_config_version": RELEASE_CONFIG_VERSION,
        "label": "fixture-release",
        "association_coverage": "gwas",
        "description": "A fixture release.",
        "source_collection": {
            "source_collection_id": "gwas-catalog-ssf",
            "inventory": {"snapshot_id": "fixture-snapshot", "directory": str(root / "inventory")},
        },
        "selection": {"where": {"store_key": "hybrid__European"}},
        "build": {
            "layout": "hybrid",
            "completion_state": "observed_only",
            "command": "build-hybrid",
            "options": {"source-reader-capability": "opengwasdb.gwas-ssf"},
            "post": {"top_hits": False, "overview": True},
        },
        "defaults": {
            "by_study_design": {
                "quantitative": {
                    "stored_effect_scale": "sd",
                    "original_effect_scale": "sd",
                    "original_sd_method": "estimated_from_source_maf",
                    "sample_size_kind": "total",
                },
            },
        },
        "release_policy": {"selection_superpopulation": "EUR"},
        "reference_resources": [
            {
                "resource_id": "fixture-ancestry-mixture",
                "kind": "ancestry_mixture",
                "location": str(root / "reference" / "ref_freqs.tsv.gz"),
                "fine_group_map": str(root / "reference" / "groups.tsv"),
            },
            {
                "resource_id": "canonical-trait-mapping-efo",
                "kind": "trait_ontology_mapping",
                "location": "resources/reference-resources/canonical-trait-mapping-efo",
            },
        ],
        "ancestry_assignment": {"reference_resource_id": "fixture-ancestry-mixture"},
        "trait_ontology_mapping": {"reference_resource_id": "canonical-trait-mapping-efo"},
        "output": {"work_root": str(root / "work")},
    }


class ReleaseConfigLoadingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="release-config-")
        self.root = Path(self._tmp.name)
        self.document = minimal_config(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, edit: Callable[[dict[str, Any]], None] | None = None) -> Path:
        document = copy.deepcopy(self.document)
        if edit is not None:
            edit(document)
        path = self.root / "release.yaml"
        path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        return path

    def load(self, edit: Callable[[dict[str, Any]], None] | None = None):
        return load_release_config(self.write(edit), REPO_ROOT)

    def assertRefused(self, edit, *fragments: str, error=ReleaseConfigError) -> None:
        with self.assertRaises(error) as caught:
            self.load(edit)
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))

    # -- valid configs --------------------------------------------------------

    def test_a_minimal_config_loads_with_its_defaults(self) -> None:
        config = self.load()
        self.assertEqual(config.label, "fixture-release")
        self.assertEqual(config.association_coverage, "gwas")
        self.assertEqual(config.access_posture, "public")
        self.assertEqual(config.source_collection_id, "gwas-catalog-ssf")
        self.assertIsNone(config.connectors)
        self.assertEqual(config.inventory_snapshot_id, "fixture-snapshot")
        self.assertEqual(config.inventory_path, self.root / "inventory" / "fixture-snapshot.tsv")
        self.assertEqual(
            config.inventory_provenance_path, self.root / "inventory" / "fixture-snapshot.meta.yaml"
        )
        self.assertEqual(config.selection.as_dict(), {"where": {"store_key": "hybrid__European"}})
        self.assertEqual(config.build.layout, "hybrid")
        self.assertEqual(config.build.post, {"top_hits": False, "overview": True})
        # A Hybrid release gets the maintained hm3 Indexed Variant Subset by default.
        self.assertEqual([entry["name"] for entry in config.indexed_subsets], ["hm3"])
        self.assertEqual(config.method_tiers["quantitative"].stored_effect_scale, "sd")
        self.assertEqual(config.info_score_threshold, "0.6")
        self.assertIsNone(config.maf_threshold)
        self.assertEqual(config.selection_superpopulation, "EUR")
        self.assertFalse(config.require_maf_filtered)
        self.assertFalse(config.trust_source_ancestry_without_af)
        self.assertEqual(config.quality_check_overrides, {})
        self.assertEqual(
            config.canonical_trait_mapping_table,
            REPO_ROOT / "resources/reference-resources/canonical-trait-mapping-efo",
        )
        self.assertEqual(
            config.required_resource_ids,
            ("fixture-ancestry-mixture", "canonical-trait-mapping-efo"),
        )
        self.assertEqual(config.work_root, self.root / "work")
        self.assertEqual(config.cores, 1)

    def test_connectors_and_every_optional_block_load(self) -> None:
        def edit(document):
            document["access_posture"] = "controlled"
            document["notes"] = "Fixture notes."
            document["source_collection"]["connectors"] = {
                "source_metadata_table": str(self.root / "table.tsv"),
                "acquisition_manifest": str(self.root / "manifest.tsv"),
            }
            # The collection's licence table (#647): a path relative to the repository root.
            document["source_collection"]["licences"] = "resources/annotations/licences/gwas-catalog-ssf.tsv"
            document["selection"] = {"analyses": ["GCST1", "GCST2"]}
            document["defaults"].update(
                source_genome_build="GRCh38",
                license="EBI GWAS Catalog terms of use",
                publication_doi="10.1/x",
                consortium="Fixture consortium",
                sample_size_scope="analysis_level",
                analysis_group_id="fixture-group",
                info_score_threshold=0.8,
                maf_threshold=0.005,
            )
            document["release_policy"].update(
                store_composition={"require_maf_filtered": True},
                trust_source_ancestry_without_af=True,
                maf_filter_exempt_genotyping_technologies=["Whole genome sequencing"],
            )
            document["quality_checks"] = {"build_eligible_rows": 5}
            document["ancestry_assignment"].update(
                maf_floor=0.01, extraction_panel=None,
                gates={"tau": 0.5, "delta": 0.2, "n_min": 200, "residual_max": 0.06},
            )
            document["effect_scale_validation"] = {
                "maf_min": 0.01, "maf_max": 0.5, "dispersion_max": 0.5, "reference_resources": [],
            }
            document["runtime"] = {"cores": 8, "min_free_gb": 10}

        config = self.load(edit)
        self.assertEqual(config.access_posture, "controlled")
        self.assertEqual(config.connectors.source_metadata_table, self.root / "table.tsv")
        self.assertEqual(config.selection.analyses, ("GCST1", "GCST2"))
        self.assertEqual(config.defaults["license"], "EBI GWAS Catalog terms of use")
        self.assertEqual(config.licences_path.relative_to(config.licences_path.parents[3]),
                         Path("resources/annotations/licences/gwas-catalog-ssf.tsv"))
        self.assertEqual(self.load(lambda document: None).licences_path, None)
        self.assertEqual(config.maf_threshold, "0.005")
        self.assertEqual(config.info_score_threshold, "0.8")
        self.assertTrue(config.require_maf_filtered)
        self.assertTrue(config.trust_source_ancestry_without_af)
        self.assertEqual(config.quality_check_overrides, {"build_eligible_rows": 5})
        self.assertEqual(config.ancestry_gates["n_min"], 200)
        self.assertEqual(config.cores, 8)

    def region_policy(self, document, **policy) -> None:
        """Give ``document`` a region policy (#300), and the QC panel it keeps."""
        document["reference_resources"].append({
            "resource_id": "qc-panel-hg38",
            "kind": "qc_panel",
            "location": "resources/reference-resources/qc-panel-hg38/qc_panel.tsv",
        })
        document["region_policy"] = {
            "region_policy_id": "sig-trans-1mb_suggestive-leads",
            "association_coverage": "signals_only",
            "trans_flank_bp": 1000000,
            "significant_p": 5.0e-8,
            "suggestive_p": 1.0e-5,
            "suggestive_lead_min_distance_bp": 100000,
            "qc_panel_resource_id": "qc-panel-hg38",
            **policy,
        }
        # A region-filtered release declares the coverage its policy filters to,
        # so the fixture is consistent unless a test makes it otherwise (#341).
        document["association_coverage"] = document["region_policy"]["association_coverage"]

    def test_every_shipped_release_config_declares_its_association_coverage(self) -> None:
        """Every release config states the coverage its bundle declares (#341).

        The value is the one `release.yaml` carries, so a candidate can write it
        without inferring it from the Store Layout.
        """
        expected = {
            "dbgap-mvp/release-afr.yaml": "gwas",
            "dbgap-mvp/release-amr.yaml": "gwas",
            "dbgap-mvp/release-eas.yaml": "gwas",
            "dbgap-mvp/release-eur.yaml": "gwas",
            "dbgap-mvp/release-meta.yaml": "gwas",
            "brainmeta-cis-eqtl/release-full.yaml": "cis",
            "broadaway-liver-eqtl/release-full.yaml": "cis",
            "eqtlgen-cis/release-full.yaml": "cis",
            "eqtlgen-cis-pilot/release-pilot-10.yaml": "cis",
            "finngen-r13/release-r13-full.yaml": "gwas",
            "finngen-r13/release-r13-probe-10.yaml": "gwas",
            "gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml": "gwas",
            "gwas-catalog-eur-hybrid/release-eur-hybrid-pilot-10.yaml": "gwas",
            "gwas-catalog-eur-hybrid/release-eur-hybrid-quant-pilot-10.yaml": "gwas",
            "gwas-catalog-ragged/release-chen-2023-european.yaml": "signals_only",
            "gwas-catalog-ragged/release-sun-2018-pilot-10.yaml": "cis_and_signals",
            "ukb-b/release-full.yaml": "gwas",
            "ukb-b/release-probe-10.yaml": "gwas",
        }
        loaded = {
            name: load_release_config(REPO_ROOT / "resources/generators" / name, REPO_ROOT).association_coverage
            for name in expected
        }
        self.assertEqual(loaded, expected)

    def test_a_config_without_an_association_coverage_is_refused(self) -> None:
        """The emitter writes the declared value, so a config cannot omit it (#341)."""
        self.assertRefused(lambda d: d.pop("association_coverage"), "association_coverage")

    def test_an_unknown_association_coverage_is_refused(self) -> None:
        for value in ("full_gwas", "full", "cis_plus_signals", "trans", "", None):
            with self.subTest(value=value):
                self.assertRefused(
                    lambda d, value=value: d.update(association_coverage=value),
                    "association_coverage",
                )

    def test_a_region_filtered_config_declares_its_region_policys_coverage(self) -> None:
        """A region policy filters to one coverage, so the release declares the same one (#341)."""
        self.assertEqual(
            self.load(lambda d: self.region_policy(d, association_coverage="cis_and_signals", cis_flank_bp=1000000))
            .association_coverage,
            "cis_and_signals",
        )
        def mismatched(document):
            self.region_policy(document, association_coverage="signals_only")
            document["association_coverage"] = "gwas"

        self.assertRefused(mismatched, "association_coverage", "region_policy")

    def test_a_region_policy_loads_with_the_qc_panel_it_keeps(self) -> None:
        from manifest_generation.region_filter import RegionPolicy

        config = self.load(self.region_policy)
        self.assertEqual(
            config.region_policy,
            RegionPolicy("sig-trans-1mb_suggestive-leads", "signals_only", 1_000_000, 5e-8, 1e-5, 100_000),
        )
        self.assertEqual(config.qc_panel_resource_id, "qc-panel-hg38")
        self.assertIn("qc-panel-hg38", config.required_resource_ids)
        cis = self.load(lambda d: self.region_policy(
            d, association_coverage="cis_and_signals", cis_flank_bp=1000000,
            region_policy_id="cis-1mb_sig-trans-1mb_suggestive-leads",
        ))
        self.assertEqual(cis.region_policy.cis_flank_bp, 1_000_000)
        self.assertIs(cis.region_policy.untargeted_keep_signals, False)
        self.assertIs(self.load(lambda d: self.region_policy(
            d, association_coverage="cis_and_signals", cis_flank_bp=1000000, untargeted_keep_signals=True,
        )).region_policy.untargeted_keep_signals, True)
        self.assertRefused(lambda d: self.region_policy(d, untargeted_keep_signals=True), "untargeted_keep_signals")
        self.assertIsNone(self.load().region_policy)
        ranged = self.load(lambda d: self.region_policy(d, suggestive_flank_bp=1000000, suggestive_min_maf=0.01))
        self.assertEqual(
            (ranged.region_policy.suggestive_flank_bp, ranged.region_policy.suggestive_min_maf), (1_000_000, 0.01)
        )

    def test_a_region_policy_is_refused_unless_it_is_complete_and_consistent(self) -> None:
        self.assertRefused(lambda d: self.region_policy(d, association_coverage="cis"),
                           "region_policy.association_coverage", "'cis'")
        self.assertRefused(lambda d: self.region_policy(d, association_coverage="cis_and_signals"),
                           "region_policy.cis_flank_bp")
        self.assertRefused(lambda d: self.region_policy(d, cis_flank_bp=1000000),
                           "region_policy.cis_flank_bp", "signals_only")
        self.assertRefused(lambda d: self.region_policy(d, significant_p=1e-4),
                           "significant_p", "suggestive_p")
        self.assertRefused(lambda d: self.region_policy(d, trans_flank_bp=-1), "trans_flank_bp")
        self.assertRefused(lambda d: self.region_policy(d, flank=1), "region_policy", "flank")
        for half in ({"suggestive_flank_bp": 1000000}, {"suggestive_min_maf": 0.01}):
            self.assertRefused(lambda d: self.region_policy(d, **half), "declared together")
        self.assertRefused(lambda d: self.region_policy(d, suggestive_flank_bp=1000000, suggestive_min_maf=0.6),
                           "suggestive_min_maf", "0.5")

        def without_panel(document):
            self.region_policy(document)
            del document["region_policy"]["qc_panel_resource_id"]
        self.assertRefused(without_panel, "qc_panel_resource_id")

        def panel_of_another_kind(document):
            self.region_policy(document, qc_panel_resource_id="fixture-ancestry-mixture")
        self.assertRefused(panel_of_another_kind, "fixture-ancestry-mixture", "qc_panel")

    def test_tissue_and_context_are_release_wide_defaults(self) -> None:
        config = self.load(lambda d: d["defaults"].update(tissue="plasma", context="SomaScan"))
        self.assertEqual((config.defaults["tissue"], config.defaults["context"]), ("plasma", "SomaScan"))

    def test_the_work_root_is_repository_relative_like_every_path(self) -> None:
        config = self.load(lambda d: d["output"].update(work_root="work/relative"))
        self.assertEqual(config.work_root, REPO_ROOT / "work/relative")

    def test_access_posture_defaults_only_when_absent(self) -> None:
        self.assertEqual(self.load(lambda d: d.pop("access_posture", None)).access_posture, "public")
        self.assertEqual(
            self.load(lambda d: d.update(access_posture="embargoed")).access_posture, "embargoed"
        )

    def test_trial_is_false_unless_the_config_declares_it(self) -> None:
        """A Trial Store Release says so in its config, as release.yaml records it (#321)."""
        self.assertFalse(self.load().trial)
        self.assertTrue(self.load(lambda d: d.update(trial=True)).trial)
        self.assertFalse(self.load(lambda d: d.update(trial=False)).trial)
        # Only a YAML boolean, as release.yaml takes it: a quoted "yes", a
        # number or null is never read as true or false.
        for value in ("yes", 1, None):
            with self.subTest(trial=value):
                self.assertRefused(lambda d, v=value: d.update(trial=v), "trial", "YAML boolean")

    def test_a_ragged_release_declares_no_indexed_subset(self) -> None:
        def edit(document):
            document["build"].update(layout="ragged", command="build-ragged-ssf")

        self.assertIsNone(self.load(edit).indexed_subsets)

    # -- refusals -------------------------------------------------------------

    def test_an_unknown_key_is_refused_at_every_level(self) -> None:
        cases = {
            "top level": lambda d: d.update(release_kind="full"),
            "source_collection": lambda d: d["source_collection"].update(store_key="x"),
            "inventory": lambda d: d["source_collection"]["inventory"].update(path="x.tsv"),
            "build": lambda d: d["build"].update(artifacts={}),
            "defaults": lambda d: d["defaults"].update(ancestry_assignment_method="x"),
            "method tier": lambda d: d["defaults"]["by_study_design"]["quantitative"].update(x=1),
            "release_policy": lambda d: d["release_policy"].update(candidates="x.tsv"),
            "store_composition": lambda d: d["release_policy"].update(
                store_composition={"require_maf_filtered": False, "x": 1}
            ),
            "reference resource": lambda d: d["reference_resources"][0].update(root="/x"),
            "ancestry_assignment": lambda d: d["ancestry_assignment"].update(enabled=True),
            "gates": lambda d: d["ancestry_assignment"].update(gates={"tau": 0.5, "x": 1}),
            "trait_ontology_mapping": lambda d: d["trait_ontology_mapping"].update(x=1),
            "output": lambda d: d["output"].update(registry_root="stores"),
            "runtime": lambda d: d.update(runtime={"cores": 1, "x": 1}),
            "build.post": lambda d: d["build"]["post"].update(overveiw=True),
            "indexed_subsets entry": lambda d: d.update(indexed_subsets=[{
                "name": "hm3", "resource_id": "hapmap3-hg38", "variant_list": "/x.txt",
                "reference_assembly": "GRCh38", "oops": 1,
            }]),
        }
        for where, edit in cases.items():
            with self.subTest(where=where):
                self.assertRefused(edit, "unknown key")

    def test_a_missing_required_field_is_refused(self) -> None:
        cases = {
            "release_config_version": lambda d: d.pop("release_config_version"),
            "label": lambda d: d.pop("label"),
            "description": lambda d: d.update(description=""),
            "source_collection_id": lambda d: d["source_collection"].pop("source_collection_id"),
            "inventory": lambda d: d["source_collection"].pop("inventory"),
            "snapshot_id": lambda d: d["source_collection"]["inventory"].pop("snapshot_id"),
            "selection": lambda d: d.pop("selection"),
            "layout": lambda d: d["build"].pop("layout"),
            "command": lambda d: d["build"].pop("command"),
            "by_study_design": lambda d: d["defaults"].pop("by_study_design"),
            "sample_size_kind": lambda d: d["defaults"]["by_study_design"]["quantitative"].pop(
                "sample_size_kind"
            ),
            "selection_superpopulation": lambda d: d["release_policy"].pop(
                "selection_superpopulation"
            ),
            "reference_resources": lambda d: d.pop("reference_resources"),
            "trait_ontology_mapping": lambda d: d.pop("trait_ontology_mapping"),
            "work_root": lambda d: d["output"].pop("work_root"),
            "acquisition_manifest": lambda d: d["source_collection"].update(
                connectors={"source_metadata_table": "t.tsv"}
            ),
        }
        for field, edit in cases.items():
            with self.subTest(field=field):
                self.assertRefused(edit, field)

    def test_the_legacy_selection_grammar_is_refused(self) -> None:
        for legacy in (
            {"store_key": "hybrid__European"},
            {"study_design": "case-control", "n_analyses": 10},
            {"pubmed_id": 29875488, "ancestry_group": "European"},
        ):
            with self.subTest(selection=legacy):
                self.assertRefused(
                    lambda d, legacy=legacy: d.update(selection=legacy),
                    "legacy Selection",
                    error=SelectionError,
                )

    def test_another_schema_version_is_refused(self) -> None:
        self.assertRefused(lambda d: d.update(release_config_version=2), "release_config_version")

    def test_the_pre_287_candidate_workflow_config_is_refused(self) -> None:
        legacy = REPO_ROOT / "resources/generators/gwas-catalog-eur-hybrid/config-full.yaml"
        with self.assertRaises(ReleaseConfigError) as caught:
            load_release_config(legacy, REPO_ROOT)
        self.assertIn("release_config_version", str(caught.exception))

    def test_a_resource_reference_must_name_a_declared_resource_of_its_kind(self) -> None:
        self.assertRefused(
            lambda d: d["ancestry_assignment"].update(reference_resource_id="absent"),
            "absent", "not a declared Reference Resource",
        )
        self.assertRefused(
            lambda d: d["trait_ontology_mapping"].update(
                reference_resource_id="fixture-ancestry-mixture"
            ),
            "trait_ontology_mapping",
        )
        self.assertRefused(
            lambda d: d["ancestry_assignment"].update(
                reference_resource_id="canonical-trait-mapping-efo"
            ),
            "'canonical-trait-mapping-efo' is a 'trait_ontology_mapping' resource",
            "'ancestry_mixture'",
        )
        self.assertRefused(
            lambda d: d.update(
                effect_scale_validation={"reference_resources": [
                    {"ancestry": "EUR", "resource_id": "absent"}
                ]}
            ),
            "absent",
        )
        self.assertRefused(
            lambda d: d["reference_resources"].append(dict(d["reference_resources"][0])),
            "twice",
        )

    def test_values_outside_their_vocabulary_are_refused(self) -> None:
        cases = {
            "access_posture": lambda d: d.update(access_posture="open"),
            "selection_superpopulation": lambda d: d["release_policy"].update(
                selection_superpopulation="European"
            ),
            "source_genome_build": lambda d: d["defaults"].update(source_genome_build="hg38"),
            "maf_threshold": lambda d: d["defaults"].update(maf_threshold=0.7),
            "info_score_threshold": lambda d: d["defaults"].update(info_score_threshold=2),
            "quality_checks": lambda d: d.update(quality_checks={"no_such_check": 1}),
            "require_maf_filtered": lambda d: d["release_policy"].update(
                store_composition={"require_maf_filtered": True}
            ),
            "trust_source_ancestry_without_af": lambda d: d["release_policy"].update(
                trust_source_ancestry_without_af="yes"
            ),
            # Only a MAF request makes the record count rows with no frequency.
            "defaults.maf_threshold": lambda d: d["release_policy"].update(
                trust_source_ancestry_without_af=True
            ),
            "cores": lambda d: d.update(runtime={"cores": 0}),
            "access_posture false": lambda d: d.update(access_posture=False),
            "access_posture empty": lambda d: d.update(access_posture=""),
            "stored_effect_scale": lambda d: d["defaults"]["by_study_design"]["quantitative"].update(
                stored_effect_scale="potato"
            ),
            "original_sd_method": lambda d: d["defaults"]["by_study_design"]["quantitative"].update(
                original_sd_method="guessed"
            ),
            "sample_size_kind": lambda d: d["defaults"]["by_study_design"]["quantitative"].update(
                sample_size_kind="most"
            ),
            "sample_size_scope": lambda d: d["defaults"].update(sample_size_scope="everywhere"),
            "post value": lambda d: d["build"]["post"].update(overview="yes"),
            "post clumps": lambda d: d["build"]["post"].update(clumps="yes"),
            "post ld_stores": lambda d: d["build"]["post"].update(ld_stores={"EUR": ""}),
            "post ld_stores shape": lambda d: d["build"]["post"].update(ld_stores=True),
            "source_collection_id": lambda d: d["source_collection"].update(
                source_collection_id="a/b"
            ),
        }
        for field, edit in cases.items():
            with self.subTest(field=field):
                self.assertRefused(edit, field.split()[0])

    def test_post_clumps_and_its_ld_store_mapping_are_carried_to_the_recipe(self) -> None:
        """`post.clumps` is on or off and `post.ld_stores` maps ancestry to path; both reach the recipe (#526)."""
        mapping = {"EUR": "/ld/hgdp1kgp-v2-EUR", "AFR": "/ld/hgdp1kgp-v2-AFR"}
        config = self.load(lambda d: d["build"]["post"].update(clumps=True, ld_stores=mapping))
        self.assertIs(config.build.post["clumps"], True)
        self.assertEqual(config.build.post["ld_stores"], mapping)

    def test_the_post_keys_are_the_ones_store_release_build_plans(self) -> None:
        from manifest_generation.candidate_workflow import load_candidate_configuration, render_build_yaml
        from manifest_generation.release_config import BUILD_POST_KEYS, BUILD_POST_MAPPING_KEYS
        from ogstores.bundle import CLUMP_LD_STORE_FLAGS, Bundle
        from ogstores.plan import plan

        ld_mappings = {key: {"EUR": str(self.root / key)} for key in CLUMP_LD_STORE_FLAGS}
        post = {"top_hits": False, "overview": True, "rho": True, "clumps": True, "validate": True, **ld_mappings}
        path = self.write(lambda d: d["build"].update(post=post))
        config = load_candidate_configuration(path, REPO_ROOT)
        store_id = "OGS-00099"
        recipe = render_build_yaml(store_id, config)
        self.assertEqual(config.base.build.post, post)
        self.assertEqual(recipe["post"], post)
        self.assertEqual(set(BUILD_POST_KEYS), post.keys())
        self.assertEqual(BUILD_POST_MAPPING_KEYS, ld_mappings.keys())

        bundle = Bundle(store_id, self.root, {"store_id": store_id}, recipe, self.root / "analyses.tsv")
        steps = {step.name: step for step in plan(bundle, artifact_root=self.root / "artifacts")}
        self.assertTrue({"rho", "clump", "overview", "validate"} <= steps.keys())
        self.assertNotIn("top-hits", steps)
        expected_ld_args = [
            item for key, flag in CLUMP_LD_STORE_FLAGS.items()
            for item in (flag, f"EUR={ld_mappings[key]['EUR']}")
        ]
        for name in ("clump", "validate"):
            with self.subTest(step=name):
                self.assertEqual(steps[name].argv[-len(expected_ld_args):], expected_ld_args)

    def test_supplementary_ld_stores_need_valid_paths_and_matching_ordinary_ancestries(self) -> None:
        config_path = str(self.root / "release.yaml")
        for key in ("ld_stores_y", "ld_stores_mt"):
            for value, expected in (
                (True, "maps an ancestry to an LD Store path"),
                ({"EUR": ""}, "both are non-empty strings"),
                ({"AFR": "/fixture/ld/afr"}, "requires an entry in post.ld_stores for AFR"),
            ):
                with self.subTest(key=key, value=value):
                    self.assertRefused(
                        lambda d: d["build"]["post"].update(
                            ld_stores={"EUR": "/fixture/ld/eur"}, **{key: value}
                        ),
                        f"{config_path}:build.post.{key}",
                        expected,
                    )

    def test_the_resolution_root_is_not_a_release_config_key(self) -> None:
        self.assertRefused(
            lambda d: d["output"].update(resolution_root="/x"), "resolution_root", "deployment"
        )

    def test_a_config_that_is_not_a_mapping_is_refused(self) -> None:
        path = self.root / "list.yaml"
        path.write_text("- a\n- b\n", encoding="utf-8")
        with self.assertRaises(ReleaseConfigError):
            load_release_config(path, REPO_ROOT)
        with self.assertRaises(ReleaseConfigError):
            load_release_config(self.root / "absent.yaml", REPO_ROOT)


GENERATORS = REPO_ROOT / "resources" / "generators"
EUR_HYBRID = GENERATORS / "gwas-catalog-eur-hybrid"


def shipped_release_configs() -> list[Path]:
    return sorted(GENERATORS.glob("*/release-*.yaml"))


@functools.cache
def shipped_provenance(path: Path) -> dict:
    """A shipped snapshot's provenance, parsed once per process (#290 review).

    Five dbGaP snapshots each list the reformat lineage of their whole
    collection, so parsing them per test made this suite twice as slow. It goes
    through the shared loader, so the tests and ``read_analysis_metadata`` share
    one parse per snapshot.
    """
    from manifest_generation.freeze import load_provenance

    return load_provenance(Path(path))


@functools.cache
def shipped_frozen_connectors(path: Path):
    """A shipped snapshot's frozen connectors, parsed and checksummed once (#290 review)."""
    from manifest_generation.freeze import load_frozen_connectors

    return load_frozen_connectors(Path(path))


def bundle_analyses(store_id: str) -> list[str]:
    with (REPO_ROOT / "stores" / store_id / "analyses.tsv").open(encoding="utf-8") as fh:
        return [row["analysis_id"] for row in csv.DictReader(fh, delimiter="\t")]


class ShippedReleaseConfigTests(unittest.TestCase):
    """Every committed release config loads and names a frozen inventory that is its own."""

    def test_every_shipped_release_config_loads_and_its_inventory_is_its_own(self) -> None:
        configs = shipped_release_configs()
        self.assertGreaterEqual(len(configs), 3)
        for path in configs:
            with self.subTest(config=path.name):
                config = load_release_config(path, REPO_ROOT)
                provenance = shipped_provenance(config.inventory_provenance_path)
                self.assertEqual(
                    frozen_for_release_problems(provenance, config.inventory_provenance_path, config),
                    [],
                )
                self.assertEqual(
                    provenance["inventory_tsv_sha256"], sha256_file(config.inventory_path)
                )
                self.assertTrue(config.canonical_trait_mapping_table.is_dir())

    def test_every_shipped_snapshot_names_permanent_connector_originals(self) -> None:
        """Provenance names where the connector originals live, never a scratch path.

        On a host that has them, each original (and the acquisition pass
        lineage) still has the sha256 the freeze recorded; the frozen subsets
        beside the inventory are checked by ``load_frozen_connectors``.
        """
        from manifest_generation.freeze import original_path

        scratch = ("/tmp/", "/data/opengwasdb/work/")
        for path in shipped_release_configs():
            config = load_release_config(path, REPO_ROOT)
            provenance = shipped_provenance(config.inventory_provenance_path)
            recorded = [
                provenance["source_metadata_table"]["original"],
                provenance["acquisition_manifest"]["original"],
            ]
            lineage = provenance["acquisition_manifest"]["original"]["pass_lineage"]
            if lineage is not None:
                recorded.append(lineage)
            for entry in recorded:
                with self.subTest(config=path.name, original=entry["path"]):
                    self.assertFalse(entry["path"].startswith(scratch), entry["path"])
                    # Inside the checkout it is recorded relative to it (#300).
                    self.assertFalse(entry["path"].startswith(str(REPO_ROOT)), entry["path"])
                    original = original_path(entry["path"])
                    if original.is_file():
                        self.assertEqual(sha256_file(original), entry["sha256"])
            table, manifest = shipped_frozen_connectors(config.inventory_provenance_path)
            self.assertEqual(len(table.rows), provenance["rows"])
            self.assertEqual(len(manifest.entries), provenance["rows"])

    def test_no_shipped_snapshot_names_a_scratch_path_anywhere_in_its_lineage(self) -> None:
        """Not in the provenance, the frozen manifest's rows, its run record or the originals it names.

        A committed snapshot names files that outlive the run that wrote it:
        an original filtered from a scratch copy is recorded where it is kept
        (#300). One work-root directory is allowed because a built release
        already binds it (``DURABLE_WORK_ROOTS``), and it must still be bound.
        """
        import csv

        from manifest_generation.freeze import original_path

        scratch = ("/tmp/", "/var/tmp/", "/data/opengwasdb/work/", f"{Path.home()}/.cache/")
        durable = tuple(DURABLE_WORK_ROOTS)
        bound: set[str] = set()

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for item in value.values():
                    yield from strings(item)
            elif isinstance(value, list):
                for item in value:
                    yield from strings(item)

        def tsv(path):
            with record_files.open_text(path) as fh:
                return list(csv.DictReader(fh, delimiter="\t"))

        for path in shipped_release_configs():
            config = load_release_config(path, REPO_ROOT)
            provenance_path = config.inventory_provenance_path
            provenance = shipped_provenance(provenance_path)
            lineage = {"provenance": provenance, "frozen manifest": tsv(
                provenance_path.parent / provenance["acquisition_manifest"]["frozen"]["path"]
            )}
            run = provenance["acquisition_manifest"]["original"]["pass_lineage"]
            if run is not None and original_path(run["path"]).is_file():
                record = yaml.safe_load(original_path(run["path"]).read_text(encoding="utf-8"))
                lineage["run record"] = record
                originals = (record or {}).get("originals")
                if originals and original_path(originals["path"]).is_file():
                    lineage["originals"] = tsv(original_path(originals["path"]))
            for where, value in lineage.items():
                with self.subTest(config=path.name, where=where):
                    texts = list(strings(value))
                    bound.update(root for root in durable if any(t.startswith(root) for t in texts))
                    self.assertEqual(
                        [
                            text for text in texts
                            if text.startswith(scratch) and not text.startswith(durable)
                        ],
                        [],
                    )
        # An allowance that no shipped snapshot uses is stale, not a licence.
        self.assertEqual(sorted(durable), sorted(bound))

    def test_the_ogs_00011_config_keeps_its_analyses_and_resolver_settings(self) -> None:
        from manifest_generation.candidate_workflow import (
            load_candidate_configuration,
            resolver_settings,
        )

        path = EUR_HYBRID / "release-eur-hybrid-full.yaml"
        config = load_candidate_configuration(path, REPO_ROOT)
        # Refreshed from the GWAS Catalog's 2026-11-19 release (#491): every
        # Analysis OGS-00011 was built from is still ready. The 2026-12-04
        # re-freeze adds exactly the re-pooled candidates the #557 pass
        # acquired, as its dispositions table records them, and loses none. The
        # 2026-12-28 freeze for the splice's connectors (#647), and the 2026-12-29
        # one with 12 se_from_p copies remade (#643), keep its ready set.
        def ready(inventory: Path) -> set[str]:
            return {row.analysis_id for row in read_inventory(inventory) if row.ready}

        self.assertEqual(config.base.inventory_path.name, "gwas-catalog-ssf-eur-hybrid-2026-12-29.tsv")
        inventories = REPO_ROOT / "resources/inventories"
        self.assertEqual(ready(config.base.inventory_path),
                         ready(inventories / "gwas-catalog-ssf-eur-hybrid-2026-12-04.tsv"))
        built_from = ready(inventories / "gwas-catalog-ssf-eur-hybrid-2026-09-22.tsv")
        before_repool = ready(inventories / "gwas-catalog-ssf-eur-hybrid-2026-11-20.tsv")
        refreshed = ready(config.base.inventory_path)
        self.assertEqual(len(built_from), 4783)
        self.assertEqual(built_from - refreshed, set())
        self.assertEqual(before_repool - refreshed, set())
        with (EUR_HYBRID / "repool-557-2026-12-04.tsv").open(newline="") as handle:
            acquired = {
                row["analysis_id"]
                for row in csv.DictReader(handle, delimiter="\t")
                if row["change"] == "acquired"
            }
        self.assertEqual(refreshed - before_repool, acquired)
        self.assertTrue(config.require_maf_filtered)
        self.assertEqual(config.target_ancestry, "EUR")
        self.assertEqual(len(config.effect_placeholder_exclusions), 48)
        self.assertEqual(set(config.maf_filter_exempt_analyses), {"GCST90428462", "GCST90428463"})
        # The resolver is passed the settings OGS-00011 was resolved under (#478): the
        # format-1 list 0.14.1 read (#557). Since the owner's review of 27 Dec 2026 (#643)
        # the pinned engine resolves, so the block names no executable. The Build
        # Recipe keeps the format-2 CPRA list (#577). Each is asserted as an exact value.
        # The resolve stage ran the resolver, so its argv is quoted in the notes as
        # evidence (#557), not listed among generator.commands.
        release = yaml.safe_load((REPO_ROOT / "stores/OGS-00011/release.yaml").read_text())
        self.assertFalse(
            any("resolve-analyses" in command for command in release["generator"]["commands"])
        )
        resolved = next(
            quoted.split() for quoted in release["notes"].split("`")[1::2]
            if quoted.split()[1:2] == ["resolve-analyses"]
        )
        settings = resolved[4:resolved.index("--n-workers")]
        v1 = "/data/opengwasdb/reference/gnomad-v4-common-hg38-v2/EUR-variants.txt.gz"
        v2 = "/data/opengwasdb/reference/gnomad-v4-common-hg38-cpra/EUR-variants.cpra.txt.gz"
        self.assertEqual(resolver_settings(config), settings)
        self.assertEqual(settings[settings.index("--variant-reference") + 1], v1)
        self.assertEqual(config.build_options["variant-reference"], v2)
        declared = config.base.resolver
        self.assertEqual((declared.executable, declared.commit), (None, None))
        self.assertEqual(declared.variant_reference, v1)

    def test_the_gwas_catalog_snapshots_refrozen_for_the_metadata_columns_keep_their_inventories(self) -> None:
        """#347 re-froze the three snapshots under new ids for two new Source Metadata Table
        columns. The Source Inventory's columns did not change, so each inventory is the
        2026-10-20 one byte for byte, and each frozen table carries the sidecar's build."""
        inventories = REPO_ROOT / "resources/inventories"
        for prefix in ("", "-pilot-10", "-quant-pilot-10"):
            with self.subTest(snapshot=prefix or "full"):
                old = inventories / f"gwas-catalog-ssf-eur-hybrid{prefix}-2026-10-20.tsv"
                new = inventories / f"gwas-catalog-ssf-eur-hybrid{prefix}-2026-10-24.tsv"
                self.assertEqual(new.read_bytes(), old.read_bytes())
                table = inventories / f"gwas-catalog-ssf-eur-hybrid{prefix}-2026-10-24.source-metadata.tsv"
                with table.open(newline="", encoding="utf-8") as handle:
                    rows = list(csv.DictReader(handle, delimiter="\t"))
                with old.open(newline="", encoding="utf-8") as handle:
                    ready = [
                        row["analysis_id"]
                        for row in csv.DictReader(handle, delimiter="\t")
                        if row["readiness_status"] in {"ok", "already_present"}
                    ]
                self.assertIn("genotyping_technology", rows[0])
                # A ready Analysis's sidecar declares GRCh38; one acquisition has no sidecar for declares nothing.
                self.assertEqual(
                    sorted(row["source_analysis_id"] for row in rows if row["source_genome_build"] == "GRCh38"),
                    sorted(ready),
                )
                self.assertEqual({row["source_genome_build"] for row in rows} - {""}, {"GRCh38"})

    def test_no_shipped_source_silently_loses_the_canonical_build_check(self) -> None:
        """The documented rule (#347): preflight compares each ready Analysis's declared
        ``source_genome_build`` with the config's default, so every shipped config names a
        default, no declaration contradicts it, and a source whose adapter writes the column
        declares it for *every* ready Analysis, never some. The other sources (FinnGen,
        eQTLGen, ukb-b, Chen, Sun) declare none, and their collection-wide default is the
        build, stated in the config."""
        from manifest_generation.candidate_workflow import load_candidate_configuration
        from manifest_generation.source_inventory import read_inventory

        writes_the_column = {
            "dbgap-mvp", "gwas-catalog-eur-hybrid", "gwas-catalog-eas-hybrid", "gwas-catalog-afr-hybrid",
        }
        for path in shipped_release_configs():
            with self.subTest(config=f"{path.parent.name}/{path.name}"):
                config = load_candidate_configuration(path, REPO_ROOT)
                default = config.defaults.get("source_genome_build")
                self.assertIn(default, ("GRCh37", "GRCh38"))
                if not config.base.inventory_provenance_path.is_file():
                    self.skipTest("snapshot absent")
                table, _manifest = shipped_frozen_connectors(config.base.inventory_provenance_path)
                ready = [row.analysis_id for row in read_inventory(config.base.inventory_path) if row.ready]
                declared = [table.row(analysis_id).get("source_genome_build", "") for analysis_id in ready]
                self.assertLessEqual({value for value in declared if value}, {default})
                if path.parent.name in writes_the_column:
                    self.assertTrue(all(declared), f"{declared.count('')} of {len(ready)} ready Analyses undeclared")
                else:
                    self.assertFalse(any(declared))

    def test_every_shipped_config_prepares_its_resolver_manifest(self) -> None:
        """The prepare stage, in-process: the pilots share the full release's declarations.

        The full release's prepare reads only the frozen Source Metadata Table
        since #347 (its MAF-exempt technologies are a canonical column), and the
        OGS-00011 regeneration ran it end to end; here the full release is held
        to the declarations step, which is what the pilots' sharing changed.
        """
        from manifest_generation.candidate_workflow import (
            collection_analysis_ids,
            derive_resolver_manifest,
            load_candidate_configuration,
            read_analysis_metadata,
            read_imputation_score_declarations,
        )
        from manifest_generation.freeze import original_path
        from manifest_generation.source_inventory import read_inventory

        # A config's Sources publish an imputation-score column when its release
        # declares one and so carries it into the resolver manifest: the
        # eur-hybrid trio, whose full release declares the 704 shared
        # declarations the pilots reuse (#287), and the EAS and AFR Hybrid
        # releases, each deriving its own from its pool's headers (#441).
        # FinnGen publishes no INFO column, so its release declares none (#288).
        declarations_by_generator = {
            "gwas-catalog-eur-hybrid": 729,  # 704 + 8 for 2026-11-20 (#491) + 17 for 2026-12-04 (#557)
            "gwas-catalog-eas-hybrid": 128,
            "gwas-catalog-afr-hybrid": 6,
            "opengwas-legacy-eur-hybrid": 10,  # the ten files with an info column (#647)
        }

        for path in shipped_release_configs():
            with self.subTest(config=path.name):
                config = load_candidate_configuration(path, REPO_ROOT)
                provenance_path = config.base.inventory_provenance_path
                provenance = shipped_provenance(provenance_path)
                if not original_path(provenance["source_metadata_table"]["original"]["path"]).is_file():
                    self.skipTest("the collection's Source Metadata Table is not on this host")
                rows = read_inventory(config.base.inventory_path)
                ready = [row.analysis_id for row in rows if row.ready]
                declares = config.imputation_score_declarations is not None
                if declares and len(ready) > 100:
                    declared = read_imputation_score_declarations(
                        config.imputation_score_declarations,
                        [row.analysis_id for row in rows],
                        lambda: collection_analysis_ids(provenance_path),
                    )
                    if config.imputation_score_declarations is not None:
                        # The GWAS Catalog pool's reviewed declarations.
                        self.assertEqual(len(declared), declarations_by_generator[path.parent.name])
                    else:
                        self.assertEqual(declared, {})
                    continue
                metadata = read_analysis_metadata(provenance_path, ready)
                manifest = derive_resolver_manifest(rows, config, metadata)
                self.assertEqual([row.analysis_id for row in manifest], ready)
                # The shared table's declarations for these Analyses, and only those.
                self.assertEqual(any(row.imputation_score_column for row in manifest), declares)

    def test_exactly_the_pilot_and_probe_configs_are_trial_store_releases(self) -> None:
        """A deliberately small release is a Trial Store Release, and its config says so (#321)."""
        declared = {
            f"{path.parent.name}/{path.name}"
            for path in shipped_release_configs()
            if load_release_config(path, REPO_ROOT).trial
        }
        self.assertEqual(
            declared,
            {
                "eqtlgen-cis-pilot/release-pilot-10.yaml",
                "finngen-r13/release-r13-probe-10.yaml",
                "gwas-catalog-eur-hybrid/release-eur-hybrid-pilot-10.yaml",
                "gwas-catalog-eur-hybrid/release-eur-hybrid-quant-pilot-10.yaml",
                "gwas-catalog-ragged/release-sun-2018-pilot-10.yaml",
                "ukb-b/release-probe-10.yaml",
            },
        )

    def test_the_pilot_configs_select_exactly_their_trial_store_releases(self) -> None:
        for name, store_id in (
            ("release-eur-hybrid-pilot-10.yaml", "OGS-00004"),
            ("release-eur-hybrid-quant-pilot-10.yaml", "OGS-00005"),
        ):
            with self.subTest(config=name):
                config = load_release_config(EUR_HYBRID / name, REPO_ROOT)
                self.assertEqual(config.selection.form, "analyses")
                self.assertEqual(sorted(config.selection.analyses), sorted(bundle_analyses(store_id)))


if __name__ == "__main__":
    unittest.main()
