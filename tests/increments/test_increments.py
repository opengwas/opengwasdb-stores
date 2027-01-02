#!/usr/bin/env python3
"""Increment Bundles: Analyses join and leave a published Hybrid under its Store id (ADR 0045, #546).

Tested at the public entry points:

- the Release Bundle contract (`bundle.check`, and `bundle-check` through
  `manifest_generation.check_bundles`) holds every `increments/<nnnn>/`;
- `ogstores.increment.fold` is the pure fold the increment route applies at
  publication;
- `ogstores.amendment` accepts a declared, published increment and still
  refuses an undeclared membership change, holding the baseline to the
  `work/` files the publication recorded (`membership_changes`), and checks an
  accepted increment against the published membership and a splice's report
  (`increment_changes`);
- the emit's increment mode (`manifest_generation.emit.emit_increment` and its
  command line) writes only `increments/<nnnn>/`;
- the attestation writer (`python3 -m ogstores.source_record`) writes
  `source-record.json` from the published release's records and the owner's
  attested digests, and refuses without them.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from manifest_generation import check_bundles
from manifest_generation import emit as emitter
from manifest_generation import generate_candidate
from ogstores import amendment, bundle, increment, manifest, paths, plan, source_record

STORE_ID = "OGS-00091"
COLUMNS = (
    "analysis_index", "analysis_id", "stored_effect_scale", "sample_size_kind", "sample_size_scope",
    "sample_size", "original_effect_scale", "original_sd_method", "assigned_ancestry",
    "ancestry_assignment_method", "checksum", "checksum_algorithm", "source_file", "source_genome_build",
    "inclusion_reason", "exclude_from_build",
)
BLANKET_LICENCE = "EBI GWAS Catalog terms of use"
QC_HEADER = ("analysis_id", "exclude_from_build", "exclusion_reason", "eaf_orientation", "eaf_orientation_measured")
EXCLUSIONS_HEADER = ("analysis_id", "source_analysis_id", "category", "reason", "detail", "exclude_from_build")
ANCESTRY_HEADER = ("analysis_id", "assigned_ancestry")
SHA_VR = "c" * 64
FINGERPRINT = {"algorithm": "opengwasdb-release-fingerprint-v1", "sha256": "d" * 64, "n_files": 10}


def row(analysis_id: str, *, excluded: str = "", seed: str = "a") -> dict[str, str]:
    """One analyses.tsv row; `excluded` is the exclusion code, empty for an admitted row."""
    return {
        "analysis_index": "", "analysis_id": analysis_id, "stored_effect_scale": "sd",
        "sample_size_kind": "total", "sample_size_scope": "analysis_level", "sample_size": "1000",
        "original_effect_scale": "sd", "original_sd_method": "declared_standardised", "assigned_ancestry": "EUR",
        "ancestry_assignment_method": "af_assigned",
        "checksum": hashlib.sha256(f"{seed}{analysis_id}".encode()).hexdigest(), "checksum_algorithm": "sha256",
        "source_file": f"/data/source/{analysis_id}.tsv", "source_genome_build": "GRCh38",
        "inclusion_reason": f"excluded: {excluded}: fixture" if excluded else "",
        "exclude_from_build": "true" if excluded else "",
    }


def fixture_sources():
    """Every source `row` names reads as the bytes its checksum is of; any other path is hashed as it is."""
    from unittest.mock import patch

    from ogstores import increment_execution

    real = increment_execution._digest_of

    def digest(path: Path, algorithm: str) -> str | OSError:
        return row(path.stem)["checksum"] if path.parent == Path("/data/source") else real(path, algorithm)

    return patch.object(increment_execution, "_digest_of", digest)


def dense_validation(root: Path, release_id: str = "parent") -> None:
    """The Dense bundle at `root` published a 0.4.0 release, the one format its Increments are built on."""
    (root / "validation.yaml").write_text(yaml.safe_dump({
        "status": "passed", "checks": {"store": "passed"},
        "observed": {"format_version": "0.4.0", "release_id": release_id},
    }), encoding="utf-8")


def tsv(header: tuple[str, ...] | list[str], rows: list[dict[str, str]]) -> str:
    return "\n".join(["\t".join(header), *("\t".join(r.get(c, "") for c in header) for r in rows)]) + "\n"


def code_of(r: dict[str, str]) -> str:
    return r["inclusion_reason"].split(": ")[1] if r["exclude_from_build"] == "true" else ""


def table_texts(rows: list[dict[str, str]], *, columns: tuple[str, ...] | list[str] = COLUMNS,
                qc_result: str = "passed", ancestry: str = "EUR") -> dict[str, str]:
    """analyses.tsv and its three sidecars for `rows`, with `analysis_index` numbered 0..n-1.

    `columns` is the analyses.tsv header; `qc_result` and `ancestry` tell one
    version's evidence from another's.
    """
    numbered = [{**r, "analysis_index": str(i)} for i, r in enumerate(rows)]
    qc = [
        {"analysis_id": r["analysis_id"], "exclude_from_build": r["exclude_from_build"],
         "exclusion_reason": code_of(r), "eaf_orientation": qc_result, "eaf_orientation_measured": "true"}
        for r in rows
    ]
    exclusions = [
        {"analysis_id": r["analysis_id"], "source_analysis_id": r["analysis_id"], "category": "effect_scale",
         "reason": code_of(r), "detail": "fixture", "exclude_from_build": "true"}
        for r in rows if r["exclude_from_build"] == "true"
    ]
    assigned = [{"analysis_id": r["analysis_id"], "assigned_ancestry": ancestry} for r in rows]
    return {
        "analyses.tsv": tsv(columns, numbered),
        "sidecars/quality_checks.tsv": tsv(QC_HEADER, qc),
        "sidecars/exclusions.tsv": tsv(EXCLUSIONS_HEADER, exclusions),
        "sidecars/ancestry.tsv": tsv(ANCESTRY_HEADER, assigned),
    }


def write_texts(root: Path, texts: dict[str, str]) -> None:
    for relative, text in texts.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def read_rows(path: Path) -> list[dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    header = lines[0].split("\t")
    return [dict(zip(header, line.split("\t"))) for line in lines[1:]]


def carry_not_imputed(root: Path, named: dict[str, str]) -> bytes:
    """The bundle at `root` carries a bound `sidecars/not_imputed.json`, as Manifest Generation writes it (#618)."""
    data = bundle.render_not_imputed(named)
    (root / "sidecars").mkdir(exist_ok=True)
    (root / bundle.NOT_IMPUTED_SIDECAR).write_bytes(data)
    build = yaml.safe_load((root / "build.yaml").read_text(encoding="utf-8"))
    build[bundle.NOT_IMPUTED_KEY] = {"sha256": hashlib.sha256(data).hexdigest()}
    (root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
    return data


def write_hybrid_bundle(registry: Path, *, store_id: str = STORE_ID, status: str = "validated",
                        layout: str = "hybrid", rows: list[dict[str, str]] | None = None,
                        columns: tuple[str, ...] | list[str] = COLUMNS) -> Path:
    root = registry / store_id
    root.mkdir(parents=True)
    release = {
        "store_id": store_id, "label": "fixture-hybrid", "association_coverage": "gwas", "status": status,
        "source_snapshot_id": "fixture-snapshot-v1", "derived_from": None, "created_at": "2026-11-01T00:00:00Z",
        "description": "Fixture Hybrid Release Bundle", "generator": {"commands": ["fixtures/generate.py"]},
    }
    build: dict[str, Any] = {
        "store_id": store_id, "layout": layout, "completion_state": "reference_completed",
        "build": {"command": "build-hybrid" if layout == "hybrid" else "build-dense-vcf",
                  "options": {"source-assembly": "hg38"}},
        "complete": {"command": "complete-hybrid" if layout == "hybrid" else "complete-dense",
                     "options": {"ld-panel": "/data/ld", "ancestry": "EUR"}},
        "post": {"top_hits": False, "rho": False, "overview": True, "validate": True},
    }
    (root / "release.yaml").write_text(yaml.safe_dump(release), encoding="utf-8")
    (root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
    (root / "validation.yaml").write_text(yaml.safe_dump({"status": "passed", "checks": {"store": "passed"}}),
                                          encoding="utf-8")
    base = rows if rows is not None else [row("A1"), row("A2"), row("X1", excluded="no_build_eligible_rows")]
    write_texts(root, table_texts(base, columns=columns))
    return root


def write_increment(bundle_root: Path, number: int = 1, *, rows: list[dict[str, str]] | None = None,
                    drops: list[dict[str, Any]] | None = None, columns: tuple[str, ...] | list[str] = COLUMNS,
                    qc_result: str = "passed", ancestry: str = "EUR", **declaration: Any) -> Path:
    directory = bundle_root / increment.INCREMENTS_DIRNAME / f"{number:04d}"
    directory.mkdir(parents=True)
    added = rows if rows is not None else [row("N1"), row("R1", excluded="ancestry_not_eur")]
    if added:
        write_texts(directory, table_texts(added, columns=columns, qc_result=qc_result, ancestry=ancestry))
    document: dict[str, Any] = {
        "increment": number, "store_id": bundle_root.name, "status": "candidate",
        "reason": "fixture increment", "created_at": "2026-11-29T00:00:00Z",
        "require_added": [], "drops": drops or [], "erratum": None,
        "acceptance": None, "accepted_warnings": [], "published": None,
    }
    if added:
        document["generator"] = {"version": "sha256:" + "b" * 64, "commands": ["fixtures/generate.py --increment"]}
        document["source_snapshot"] = {"inventory_snapshot_id": "fixture-snapshot-v2"}
    document.update(declaration)
    (directory / increment.INCREMENT_FILE).write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return directory


SOURCE_RECORD = {
    "rsid_conflict_policy": "drop", "source_assembly": "hg38", "variant_reference_sha256": SHA_VR,
    "reference_panel_sha256": None, "ld_panel_digest": "ldpanel:" + "e" * 64,
    "indexed_subsets": {"hm3": {"variant_list_path": "/data/hm3.txt", "overflow_only": "skip"}},
    "attested_by": "Owner Name", "evidence": {
        "rsid_conflict_policy": "records/build.json argv --on-rsid-conflict; validation.yaml",
        "source_assembly": "work/analyses.tsv effective assembly",
        "variant_reference_sha256": "owner attestation",
        "reference_panel_sha256": "build argv has no --reference-panel",
        "ld_panel_digest": "owner attestation",
        "indexed_subsets": {"hm3": "records/completion-indexed-subset-hm3.json argv"},
    },
}


def edit_increment(directory: Path, **changes: Any) -> None:
    path = directory / increment.INCREMENT_FILE
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document.update(changes)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def accept(directory: Path, *, reviewed: list[str] | None = None, with_source_record: bool = True) -> None:
    """The owner's acceptance, bound to the increment's ids and bytes."""
    if with_source_record and not (directory / increment.SOURCE_RECORD_FILE).exists():
        (directory / increment.SOURCE_RECORD_FILE).write_text(json.dumps(SOURCE_RECORD, indent=2), encoding="utf-8")
    loaded = yaml.safe_load((directory / increment.INCREMENT_FILE).read_text(encoding="utf-8"))
    ids = reviewed
    if ids is None:
        ids = [d["analysis_id"] for d in loaded.get("drops") or []]
        if (directory / "analyses.tsv").exists():
            ids += [line.split("\t")[1] for line in (directory / "analyses.tsv").read_text().splitlines()[1:]]
    edit_increment(directory, status="accepted", acceptance={
        "accepted_by": "Owner Name", "accepted_at": "2026-11-29T12:00:00Z",
        "reviewed_analysis_ids": sorted(ids), "content_sha256": increment.content_sha256(directory),
    })


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def materialise_work(bundle_root: Path, artifacts: Path) -> None:
    store_id = bundle_root.name
    manifest.materialise_build_manifest(
        bundle_root / "analyses.tsv",
        paths.build_manifest_path(store_id, root=artifacts),
        paths.build_manifest_sidecar_path(store_id, root=artifacts),
    )


def publish(bundle_root: Path, number: int, artifacts: Path) -> None:
    """What the route does at publication, for the bundle and `work/` files (ADR 0045 §6)."""
    loaded = bundle.load(bundle_root.name, registry_root=bundle_root.parent)
    removed = increment.fold_removals(loaded, number)
    write_texts(bundle_root, increment.fold(loaded, number))
    for relative in removed:
        (bundle_root / relative).unlink()
    materialise_work(bundle_root, artifacts)
    store_id = bundle_root.name
    directory = bundle_root / increment.INCREMENTS_DIRNAME / f"{number:04d}"
    edit_increment(directory, status="published", published={
        "release_id": f"release-{number}", "source_release_id": f"release-{number - 1}",
        "increment_release_id": f"increment-{number}", "source_fingerprint": FINGERPRINT,
        "published_at": "2026-11-30T00:00:00Z", "archive": f"/data/stores/{store_id}/replaced/2026113{number}T000000Z",
        "manifest_sha256": sha256_file(paths.build_manifest_path(store_id, root=artifacts)),
        "exclusions_sha256": sha256_file(paths.build_manifest_sidecar_path(store_id, root=artifacts)),
    })
    register_p = paths.record_path(store_id, "completion-register", root=artifacts)
    register = json.loads(register_p.read_text()) if register_p.is_file() else {"step": "completion-register"}
    register.setdefault("increments", []).append({
        "increment": number,
        "manifest_sha256": sha256_file(paths.build_manifest_path(store_id, root=artifacts)),
        "exclusions_sha256": sha256_file(paths.build_manifest_sidecar_path(store_id, root=artifacts)),
    })
    register_p.parent.mkdir(parents=True, exist_ok=True)
    register_p.write_text(json.dumps(register))


def forced_rebuild(bundle_root: Path, artifacts: Path) -> None:
    """What `--config force=1` leaves: work/ rematerialised from the bundle, a register record with no increments."""
    materialise_work(bundle_root, artifacts)
    register_p = paths.record_path(bundle_root.name, "completion-register", root=artifacts)
    register_p.write_text(json.dumps({"step": "completion-register", "inputs": []}))


def write_selection(path: Path, ids: list[str], column: str = "accession") -> Path:
    """An explicit increment roster, in the shape of #557's joiners table."""
    path.write_text("\n".join([f"{column}\ttrait", *(f"{a}\tTrait {a}" for a in ids)]) + "\n", encoding="utf-8")
    return path


class IncrementTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.registry = Path(self._tmp.name) / "stores"
        self.registry.mkdir()
        self.artifacts = Path(self._tmp.name) / "artifacts"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def load(self, store_id: str = STORE_ID) -> bundle.Bundle:
        return bundle.load(store_id, registry_root=self.registry)

    def errors(self, store_id: str = STORE_ID) -> list[str]:
        return list(bundle.check(self.load(store_id), registry_root=self.registry))

    def assert_refused(self, fragment: str, store_id: str = STORE_ID) -> None:
        errors = self.errors(store_id)
        self.assertTrue(any(fragment in e for e in errors), f"{fragment!r} not in {errors}")


class TestTheContract(IncrementTestCase):
    def test_a_bundle_with_no_increments_and_a_candidate_increment_both_pass(self) -> None:
        root = write_hybrid_bundle(self.registry)
        self.assertEqual(self.errors(), [])
        before = (root / "analyses.tsv").read_bytes()
        write_increment(root)
        self.assertEqual(self.errors(), [])
        self.assertEqual((root / "analyses.tsv").read_bytes(), before)

    def test_bundle_check_runs_the_increment_contract(self) -> None:
        root = write_hybrid_bundle(self.registry)
        write_increment(root, rows=[row("A1")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = check_bundles.main(["--registry-root", str(self.registry)])
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("already in the bundle", out.getvalue())

    def test_the_increments_columns_must_be_the_bundles(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        lines = [line.split("\t") for line in (directory / "analyses.tsv").read_text().splitlines()]
        swapped = ["\t".join([*fields[:4], fields[5], fields[4], *fields[6:]]) for fields in lines]
        (directory / "analyses.tsv").write_text("\n".join(swapped) + "\n", encoding="utf-8")
        self.assert_refused("columns are not the bundle's columns")

    def test_an_undeclared_replace_or_readmission_is_refused(self) -> None:
        for existing in ("A1", "X1"):
            with self.subTest(existing=existing):
                shutil.rmtree(self.registry / STORE_ID, ignore_errors=True)
                root = write_hybrid_bundle(self.registry)
                write_increment(root, rows=[row(existing, seed="b")])
                self.assert_refused(f"{existing!r} is already in the bundle")

    def test_numbering_open_increments_and_stray_entries(self) -> None:
        root = write_hybrid_bundle(self.registry)
        write_increment(root, 2)
        self.assert_refused("numbered from 1 with no gaps")
        shutil.rmtree(root / "increments")
        write_increment(root, 1)
        write_increment(root, 2, rows=[row("N2")])
        self.assert_refused("at most one open increment")
        shutil.rmtree(root / "increments")
        (root / "increments" / "first").mkdir(parents=True)
        self.assert_refused("not a four-digit increment directory")

    def test_only_a_reference_completed_hybrid_or_dense_store_takes_an_increment(self) -> None:
        for layout, state in (("ragged", "reference_completed"), ("dense", "observed_only"),
                              ("hybrid", "observed_only")):
            with self.subTest(layout=layout, state=state):
                shutil.rmtree(self.registry / STORE_ID, ignore_errors=True)
                root = write_hybrid_bundle(self.registry, layout=layout)
                recipe = yaml.safe_load((root / "build.yaml").read_text())
                (root / "build.yaml").write_text(yaml.safe_dump({**recipe, "completion_state": state}))
                write_increment(root)
                self.assert_refused("only a Reference-Completed Hybrid or Dense release")

    def test_a_dense_store_takes_an_increment_only_at_format_0_4_0(self) -> None:
        root = write_hybrid_bundle(self.registry, layout="dense")
        write_increment(root)
        for observed in (None, {"format_version": "0.3.0"}):
            with self.subTest(observed=observed):
                (root / "validation.yaml").write_text(yaml.safe_dump({
                    "status": "passed", "checks": {"store": "passed"}, "observed": observed}))
                self.assert_refused("a Dense Store takes an increment only at format 0.4.0")
        dense_validation(root)
        self.assertEqual(self.errors(), [])

    def test_a_dense_increment_carries_no_not_imputed_table(self) -> None:
        """`complete-dense` takes no such table, so an Analysis named in one would be imputed after all."""
        root = write_hybrid_bundle(self.registry, layout="dense")
        dense_validation(root)
        directory = write_increment(root)
        (directory / "sidecars" / increment.NOT_IMPUTED_NAME).write_bytes(bundle.render_not_imputed({"N1": "sparse"}))
        self.assert_refused("a Dense completion takes no such table")

    def several_sources(self, rows: list[dict[str, str]], *, store_id: str = "OGS-00009",
                        declared: bool = True) -> list[str]:
        """The contract's errors for an Increment of the excepted Dense Store that admits `rows`."""
        columns = (*COLUMNS, "publication_pmid")
        shutil.rmtree(self.registry, ignore_errors=True)
        root = write_hybrid_bundle(self.registry, store_id=store_id, layout="dense", columns=columns)
        dense_validation(root)
        source = {
            **{key: "fixture" for key in increment.SOURCE_KEYS}, "source_collection_id": "legacy",
            "inventory_tsv_sha256": "a" * 64, "resolver_receipt_sha256": "a" * 64,
            "resolver": {"settings_digest": "a" * 64}, "collection_policy_digest": "a" * 64, "rows": len(rows),
            "redistribution": {"terms": "t", "url": "u", "read_on": "2026-11-01", "status": "permitted"},
        }
        snapshot = {"sources": [source]} if declared else {"inventory_snapshot_id": "fixture-snapshot-v2"}
        directory = write_increment(root, rows=rows, columns=columns, source_snapshot=snapshot)
        if declared:
            (directory / "sidecars" / increment.SOURCE_COLLECTIONS_SIDECAR).write_text(tsv(
                increment.SOURCE_COLLECTIONS_COLUMNS,
                [{"analysis_id": r["analysis_id"], "source_collection_id": "legacy"} for r in rows]))
        return bundle.check(bundle.load(store_id, registry_root=self.registry), registry_root=self.registry)

    def test_ogs_00009_takes_the_data_sets_the_owner_named_and_no_other(self) -> None:
        """The owner's exception of 29 December 2026 to the one-source rule (ADR 0046's amendment)."""
        mbatchou, zoodsma = {"publication_pmid": "34017140"}, {"publication_pmid": "41044249"}
        named = [row("ukb-d-50_irnt"), row("ukb-a-35"), {**row("GCST90013791"), **mbatchou},
                 {**row("GCST90449363"), **zoodsma, "sample_size": "434646"}]
        self.assertEqual(self.several_sources(named), [])
        for other in (
            row("ukb-e-50_AFR"), row("ieu-a-2"), {**row("GCST90013800"), "publication_pmid": "33959723"},
            # The Zoodsma set the Catalog labels European, whose N adds the African and mixed samples.
            {**row("GCST90449900"), **zoodsma, "sample_size": "450015"},
        ):
            with self.subTest(other["analysis_id"]):
                found = self.several_sources([*named, other])
                self.assertEqual(len(found), 1, found)
                self.assertIn(f"1 rows are in no data set the owner admitted to OGS-00009 (['{other['analysis_id']}'])",
                              found[0])
        self.assertTrue(any("names each Source Collection and its redistribution terms" in e
                            for e in self.several_sources(named, declared=False)))
        # The exception is this Store's: another keeps the one-source rule.
        self.assertTrue(any("is not a shared Hybrid" in e for e in self.several_sources(named, store_id="OGS-00017")))

    def test_an_increment_needs_a_validated_bundle(self) -> None:
        root = write_hybrid_bundle(self.registry, status="accepted")
        write_increment(root)
        self.assert_refused("validated")

    def test_drops_name_admitted_analyses_and_a_defect_needs_an_erratum(self) -> None:
        root = write_hybrid_bundle(self.registry)
        write_increment(root, rows=[], drops=[{"analysis_id": "X1", "reason": "fixture", "defect": False}])
        self.assert_refused("'X1' is not an admitted Analysis")
        shutil.rmtree(root / "increments")
        write_increment(root, rows=[], drops=[{"analysis_id": "A1", "reason": "z mis-scaled", "defect": True}])
        self.assert_refused("erratum")
        edit_increment(root / "increments" / "0001", erratum={"issue": "opengwas/opengwasdb-stores#532", "text": "x"})
        self.assertEqual(self.errors(), [])

    def test_a_required_id_must_be_admitted(self) -> None:
        root = write_hybrid_bundle(self.registry)
        write_increment(root, require_added=["R1"])
        self.assert_refused("require_added 'R1' is not an admitted row")

    def test_the_increments_sidecars_carry_the_bundles_headers_and_ancestry_evidence(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        (directory / "sidecars" / "ancestry.tsv").write_text("analysis_id\tassigned_ancestry\nN1\tEUR\n")
        self.assert_refused("no ancestry evidence for 'R1'")
        (directory / "sidecars" / "ancestry.tsv").write_text("analysis_id\tancestry\nN1\tEUR\nR1\tEUR\n")
        self.assert_refused("header")

    def test_acceptance_is_bound_to_the_reviewed_ids_and_the_bytes(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        edit_increment(directory, status="accepted")
        self.assert_refused("acceptance")
        accept(directory)
        self.assertEqual(self.errors(), [])

        (directory / "analyses.tsv").write_text((directory / "analyses.tsv").read_text().replace("\t1000\t", "\t2000\t"))
        self.assert_refused("content_sha256")

    def test_the_reviewed_ids_are_exactly_the_increments_rows_and_drops(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        accept(directory, reviewed=["N1"])
        self.assert_refused("reviewed_analysis_ids")

    def test_an_accepted_increment_carries_an_attested_source_record(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        accept(directory, with_source_record=False)
        self.assert_refused("source-record.json")
        shutil.rmtree(root / "increments")
        directory = write_increment(root)
        (directory / increment.SOURCE_RECORD_FILE).write_text(json.dumps({**SOURCE_RECORD, "attested_by": ""}))
        accept(directory)
        self.assert_refused("attested_by")

    def test_increment_status_transitions(self) -> None:
        self.assertEqual(increment.validate_transition("candidate", "accepted"), [])
        self.assertEqual(increment.validate_transition("accepted", "published"), [])
        self.assertEqual(increment.validate_transition("accepted", "withdrawn"), [])
        self.assertNotEqual(increment.validate_transition("candidate", "published"), [])
        self.assertNotEqual(increment.validate_transition("published", "candidate"), [])
        self.assertNotEqual(increment.validate_transition("published", "withdrawn"), [])

    def test_a_published_flag_needs_its_published_block(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        accept(directory)
        edit_increment(directory, status="published")
        self.assert_refused("published")


class TestTheFold(IncrementTestCase):
    def test_it_appends_rows_and_sets_drops_leaving_every_other_byte(self) -> None:
        root = write_hybrid_bundle(self.registry, rows=[row("A1"), row("A2"), row("A3"),
                                                         row("X1", excluded="no_build_eligible_rows")])
        directory = write_increment(root, drops=[{"analysis_id": "A2", "reason": "z mis-scaled", "defect": True}],
                                    erratum={"issue": "opengwas/opengwasdb-stores#532", "text": "mis-scaled"})
        accept(directory)
        before = (root / "analyses.tsv").read_text().splitlines()

        texts = increment.fold(self.load(), 1)

        after = texts["analyses.tsv"].splitlines()
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[1], before[1])
        self.assertEqual(after[3:5], before[3:5])
        dropped = dict(zip(COLUMNS, after[2].split("\t")))
        self.assertEqual(dropped["exclude_from_build"], "true")
        self.assertEqual(dropped["inclusion_reason"], "excluded: removed_in_increment_0001: z mis-scaled")
        appended = [dict(zip(COLUMNS, line.split("\t"))) for line in after[5:]]
        self.assertEqual([(r["analysis_index"], r["analysis_id"]) for r in appended], [("4", "N1"), ("5", "R1")])
        qc = [line.split("\t") for line in texts["sidecars/quality_checks.tsv"].splitlines()]
        self.assertEqual([r[0] for r in qc[1:]], ["A1", "A2", "A3", "X1", "N1", "R1"])
        self.assertEqual(qc[2][1:3], ["true", "removed_in_increment_0001"])
        exclusions = texts["sidecars/exclusions.tsv"].splitlines()
        self.assertEqual([line.split("\t")[0] for line in exclusions[1:]], ["X1", "R1", "A2"])
        self.assertIn("removed_in_increment_0001\tz mis-scaled", exclusions[-1])

    def test_the_folded_derived_manifest_is_the_spliced_order(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root, rows=[row("N1"), row("N2")],
                                    drops=[{"analysis_id": "A1", "reason": "fixture", "defect": False}])
        accept(directory)
        write_texts(root, increment.fold(self.load(), 1))
        materialise_work(root, self.artifacts)
        derived = paths.build_manifest_path(STORE_ID, root=self.artifacts).read_text().splitlines()
        self.assertEqual([line.split("\t")[:2] for line in derived[1:]], [["0", "A2"], ["1", "N1"], ["2", "N2"]])

    def test_a_folded_bundle_passes_the_contract_and_its_fold_is_checked(self) -> None:
        root = write_hybrid_bundle(self.registry)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        self.assertEqual(self.errors(), [])

        text = (root / "analyses.tsv").read_text()
        (root / "analyses.tsv").write_text(text.replace("/data/source/N1.tsv", "/data/source/other.tsv"))
        self.assert_refused("increment 0001 row 'N1' is not folded")

    def test_a_later_increment_may_drop_an_earlier_addition(self) -> None:
        root = write_hybrid_bundle(self.registry)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        accept(write_increment(root, 2, rows=[], drops=[{"analysis_id": "N1", "reason": "fixture", "defect": False}]))
        self.assertEqual(self.errors(), [])
        publish(root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])


class TestColumnsAtTheirFirstUse(IncrementTestCase):
    """OGS-00009's bundle predates the reader, assembly and floor columns its new rows need (#647)."""

    BROUGHT = ("source_reader_capability", "source_assembly", "maf_threshold", "eaf_source")

    def dense_bundle(self, assembly: dict[str, str] | None = None) -> Path:
        old = {"source_genome_build": "GRCh37"}
        root = write_hybrid_bundle(self.registry, layout="dense", rows=[{**row("A1"), **old}, {**row("A2"), **old}])
        dense_validation(root)
        build = yaml.safe_load((root / "build.yaml").read_text())
        build["build"]["options"] = {"source-reader-capability": "opengwasdb.gwas-vcf",
                                     **({"source-assembly": "hg19"} if assembly is None else assembly)}
        (root / "build.yaml").write_text(yaml.safe_dump(build))
        return root

    def ssf(self, analysis_id: str, **changes: str) -> dict[str, str]:
        return {**row(analysis_id), "source_reader_capability": "opengwasdb.gwas-ssf", "source_assembly": "hg38",
                "maf_threshold": "0.02", "eaf_source": "", **changes}

    def test_the_fold_gives_older_rows_each_columns_default(self) -> None:
        root = self.dense_bundle()
        write_increment(root, rows=[self.ssf("N1")], columns=(*COLUMNS, *self.BROUGHT))
        self.assertEqual(self.errors(), [])

        lines = [line.split("\t") for line in increment.fold(self.load(), 1)["analyses.tsv"].splitlines()]

        self.assertEqual(tuple(lines[0]), (*COLUMNS, *self.BROUGHT))
        self.assertEqual([r[len(COLUMNS):] for r in lines[1:]],
                         [["", "", "NaN", ""], ["", "", "NaN", ""], ["opengwasdb.gwas-ssf", "hg38", "0.02", ""]])

    def test_a_published_increment_older_than_the_columns_still_matches_its_fold(self) -> None:
        columns = (*COLUMNS, *self.BROUGHT)
        before = write_hybrid_bundle(self.registry)
        accept(write_increment(before, rows=[row("N0")]))
        publish(before, 1, self.artifacts)
        accept(write_increment(before, 2, rows=[self.ssf("N1")], columns=columns))
        publish(before, 2, self.artifacts)
        self.assertEqual(self.errors(), [])

    def test_a_column_out_of_order_or_not_optional_is_refused(self) -> None:
        for brought in (("maf_threshold", "source_assembly"), ("source_assembly", "tissue")):
            with self.subTest(brought=brought):
                shutil.rmtree(self.registry / STORE_ID, ignore_errors=True)
                write_increment(self.dense_bundle(), rows=[self.ssf("N1")], columns=(*COLUMNS, *brought))
                self.assert_refused("columns are not the bundle's columns")

    def test_a_row_read_on_another_assembly_than_its_files_is_refused(self) -> None:
        for changes in ({"source_assembly": ""}, {"source_genome_build": "GRCh37"}):
            with self.subTest(changes=changes):
                shutil.rmtree(self.registry / STORE_ID, ignore_errors=True)
                write_increment(self.dense_bundle(), rows=[self.ssf("N1", **changes)],
                                columns=(*COLUMNS, *self.BROUGHT))
                self.assert_refused("its `source_assembly` must name its file's assembly")

    def test_the_assembly_is_the_one_the_build_takes_however_the_recipe_spells_it(self) -> None:
        for recipe in ({"--source-assembly": "hg19"}, {"source-assembly=hg19": True}, {}):  # the engine's own default is hg19
            with self.subTest(recipe=recipe):
                shutil.rmtree(self.registry / STORE_ID, ignore_errors=True)
                write_increment(self.dense_bundle(recipe), rows=[self.ssf("N1", source_assembly="")],
                                columns=(*COLUMNS, *self.BROUGHT))
                self.assert_refused("would be read as hg19")

    def test_a_column_maps_own_build_is_left_to_the_engine(self) -> None:
        mapped = self.ssf("N1", source_assembly="", source_reader_capability="opengwasdb.column-map")
        write_increment(self.dense_bundle({}), rows=[mapped], columns=(*COLUMNS, *self.BROUGHT))
        self.assertFalse([e for e in self.errors() if "would be read as" in e])
        shutil.rmtree(self.registry / STORE_ID)  # but the recipe's assembly comes before the map's
        write_increment(self.dense_bundle(), rows=[mapped], columns=(*COLUMNS, *self.BROUGHT))
        self.assert_refused("would be read as hg19")

    def test_a_replacement_answers_for_a_floor_its_increment_brings(self) -> None:
        columns = (*COLUMNS, "maf_threshold")
        for floor, message in (("0.02", "changes whether its maf_threshold filter applies"), ("NaN", None)):
            with self.subTest(floor=floor):
                shutil.rmtree(self.registry / STORE_ID, ignore_errors=True)
                root = write_hybrid_bundle(self.registry)
                write_increment(root, rows=[repaired("A1", maf_threshold=floor)], columns=columns,
                                replacements=[{**FAULT, "analysis_ids": ["A1"]}])
                found = [e for e in self.errors() if "maf_threshold" in e]
                self.assertEqual(bool(found), message is not None, found)
                if message:
                    self.assertIn(message, found[0])

    def test_a_withdrawn_increment_may_have_brought_a_column_no_fold_did(self) -> None:
        root = write_hybrid_bundle(self.registry)
        write_increment(root, rows=[{**row("N1"), "eaf_source": ""}], columns=(*COLUMNS, "eaf_source"),
                        status="withdrawn")
        accept(write_increment(root, 2, rows=[{**row("N2"), "maf_threshold": "0.02"}],
                               columns=(*COLUMNS, "maf_threshold")))
        self.assertEqual(self.errors(), [])
        publish(root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])


class TestTheFoldRebindsTheNotImputedTable(IncrementTestCase):
    """An accepted drop of a named Analysis leaves the active not-imputed table in the same fold (ADR 0045 §2, #618).

    The dropped row stays as an excluded audit row; the table names only
    Analyses the folded release builds, rebound in build.yaml. Its last name
    takes the table and binding with it. The predecessor's table is in the
    increment's history (the archived bundle), not the active one.
    """

    R1, R2 = "n column counts studies (fixture 1)", "n column counts studies (fixture 2)"

    def bundle_with(self, named: dict[str, str]) -> Path:
        root = write_hybrid_bundle(self.registry, rows=[row("A1"), row("A2"), row("A3"),
                                                         row("X1", excluded="no_build_eligible_rows")])
        carry_not_imputed(root, named)
        recipe = root / "build.yaml"
        recipe.write_text("# A reviewed recipe's comment, kept by the fold.\n" + recipe.read_text(encoding="utf-8"))
        self.assertEqual(self.errors(), [])
        return root

    def drop(self, root: Path, *ids: str) -> None:
        accept(write_increment(root, rows=[], drops=[
            {"analysis_id": a, "reason": "fixture", "defect": False} for a in ids]))

    def recipe(self, root: Path) -> dict[str, Any]:
        return yaml.safe_load((root / "build.yaml").read_text(encoding="utf-8"))

    def test_a_drop_of_one_named_analysis_rebinds_the_rest(self) -> None:
        root = self.bundle_with({"A1": self.R1, "A2": self.R2})
        before = self.recipe(root)
        self.drop(root, "A2")
        texts = increment.fold(self.load(), 1)
        self.assertEqual(increment.fold_removals(self.load(), 1), ())
        kept = bundle.render_not_imputed({"A1": self.R1})
        self.assertEqual(texts[bundle.NOT_IMPUTED_SIDECAR], kept.decode())
        after = yaml.safe_load(texts["build.yaml"])
        self.assertEqual(after, {**before, bundle.NOT_IMPUTED_KEY: {"sha256": hashlib.sha256(kept).hexdigest()}})
        publish(root, 1, self.artifacts)
        self.assertEqual(self.errors(), [])
        audit = {r["analysis_id"]: r for r in read_rows(root / "analyses.tsv")}
        self.assertEqual(audit["A2"]["exclude_from_build"], "true")
        self.assertEqual(self.load().not_imputed_path, root / bundle.NOT_IMPUTED_SIDECAR)

    def test_the_last_named_drop_takes_the_table_and_its_binding(self) -> None:
        root = self.bundle_with({"A2": self.R2})
        before = self.recipe(root)
        self.drop(root, "A2", "A3")
        texts = increment.fold(self.load(), 1)
        self.assertNotIn(bundle.NOT_IMPUTED_SIDECAR, texts)
        self.assertEqual(increment.fold_removals(self.load(), 1), (bundle.NOT_IMPUTED_SIDECAR,))
        expected = {k: v for k, v in before.items() if k != bundle.NOT_IMPUTED_KEY}
        self.assertEqual(yaml.safe_load(texts["build.yaml"]), expected)
        self.assertTrue(texts["build.yaml"].startswith("# A reviewed recipe's comment, kept by the fold.\n"))
        publish(root, 1, self.artifacts)
        self.assertEqual(self.errors(), [])
        self.assertFalse((root / bundle.NOT_IMPUTED_SIDECAR).exists())
        self.assertNotIn(bundle.NOT_IMPUTED_KEY, self.recipe(root))
        self.assertTrue((root / "increments" / "0001" / increment.INCREMENT_FILE).is_file())

    def test_a_drop_of_an_unnamed_analysis_leaves_the_table_and_recipe_byte_for_byte(self) -> None:
        root = self.bundle_with({"A1": self.R1})
        self.drop(root, "A2")
        texts = increment.fold(self.load(), 1)
        self.assertNotIn("build.yaml", texts)
        self.assertNotIn(bundle.NOT_IMPUTED_SIDECAR, texts)
        self.assertEqual(increment.fold_removals(self.load(), 1), ())
        self.assertIsNone(increment.not_imputed_change(self.load(), 1))

    def test_the_fold_names_the_declaration_it_replaces_the_names_it_removes_and_what_it_leaves(self) -> None:
        both = bundle.render_not_imputed({"A1": self.R1, "A2": self.R2})
        rest = bundle.render_not_imputed({"A2": self.R2})
        root = self.bundle_with({"A1": self.R1, "A2": self.R2})
        self.drop(root, "A3", "A1")
        self.assertEqual(increment.not_imputed_change(self.load(), 1), {
            "sha256_before": hashlib.sha256(both).hexdigest(), "removed": ["A1"],
            "sha256_after": hashlib.sha256(rest).hexdigest(),
        })
        publish(root, 1, self.artifacts)
        self.drop_next(root, 2, "A2")
        self.assertEqual(increment.not_imputed_change(self.load(), 2), {
            "sha256_before": hashlib.sha256(rest).hexdigest(), "removed": ["A2"], "sha256_after": None,
        })

    def drop_next(self, root: Path, number: int, *ids: str) -> None:
        accept(write_increment(root, number, rows=[], drops=[
            {"analysis_id": a, "reason": "fixture", "defect": False} for a in ids]))

    def test_published_not_imputed_evidence_must_explain_only_the_increment_s_own_drops(self) -> None:
        root = self.bundle_with({"A2": self.R2})
        before = hashlib.sha256(bundle.render_not_imputed({"A2": self.R2})).hexdigest()
        self.drop(root, "A2")
        publish(root, 1, self.artifacts)
        directory = root / "increments" / "0001"
        published = yaml.safe_load((directory / increment.INCREMENT_FILE).read_text())["published"]
        good = {"sha256_before": before, "removed": ["A2"], "sha256_after": None}
        edit_increment(directory, published={**published, "not_imputed": good})
        self.assertEqual(self.errors(), [])
        for bad, fragment in (
            ({**good, "removed": ["A1"]}, "names A1, which the increment does not drop"),
            ({**good, "removed": []}, "is not a non-empty list"),
            ({**good, "sha256_before": "x"}, "`sha256_before` 'x' is not a sha256"),
            ({**good, "sha256_after": before}, "a fold that changes no declaration records none"),
            ({"sha256_before": before, "removed": ["A2"]}, "must be a mapping of exactly"),
        ):
            with self.subTest(fragment=fragment):
                edit_increment(directory, published={**published, "not_imputed": bad})
                self.assert_refused(fragment)
                self.assertTrue(all("`published.not_imputed`" in e for e in self.errors()), self.errors())

    def test_a_table_that_is_not_the_bound_one_does_not_fold(self) -> None:
        root = self.bundle_with({"A1": self.R1, "A2": self.R2})
        (root / bundle.NOT_IMPUTED_SIDECAR).write_text('{"A1": "edited", "A2": "edited"}\n')
        self.drop(root, "A2")
        for fold in (increment.fold, increment.fold_removals):
            with self.assertRaisesRegex(increment.IncrementError, "build.yaml binds"):
                fold(self.load(), 1)

    def test_a_correction_still_refuses_before_any_table_is_read(self) -> None:
        root = self.bundle_with({"A1": self.R1})
        directory = write_increment(root, rows=[], drops=[{"analysis_id": "A1", "reason": "x", "defect": False}])
        edit_increment(directory, corrections=[])
        for fold in (increment.fold, increment.fold_removals):
            with self.assertRaisesRegex(increment.IncrementError, "declares a correction"):
                fold(self.load(), 1)


class TestTheAmendmentCheck(IncrementTestCase):
    def test_an_open_increment_changes_no_published_membership(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])

    def test_an_undeclared_row_is_refused_and_points_to_an_increment_bundle(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        write_texts(root, table_texts([row("A1"), row("A2"), row("X1", excluded="no_build_eligible_rows"),
                                       row("H1")]))
        changes = amendment.membership_changes(self.load(), self.artifacts)
        self.assertEqual(len(changes), 1, changes)
        self.assertIn("analysis 'H1' added", changes[0])
        self.assertIn("Increment Bundle (ADR 0045)", changes[0])

    def test_a_published_increment_with_both_work_files_passes_including_a_later_drop(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])
        accept(write_increment(root, 2, rows=[], drops=[{"analysis_id": "N1", "reason": "fixture", "defect": False}]))
        publish(root, 2, self.artifacts)
        self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])

    def test_a_fold_whose_exclusions_file_was_not_rewritten_is_refused(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        sidecar = paths.build_manifest_sidecar_path(STORE_ID, root=self.artifacts)
        old_sidecar = sidecar.read_bytes()
        accept(write_increment(root, rows=[], drops=[{"analysis_id": "A1", "reason": "fixture", "defect": False}]))
        publish(root, 1, self.artifacts)
        sidecar.write_bytes(old_sidecar)
        changes = amendment.membership_changes(self.load(), self.artifacts)
        self.assertTrue(any("exclusions" in c for c in changes), changes)

    def test_work_files_no_publication_recorded_are_refused(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        derived = paths.build_manifest_path(STORE_ID, root=self.artifacts)
        derived.write_text(derived.read_text() + "")  # same bytes: still recorded
        self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])
        edit_increment(root / "increments" / "0001", published={
            **yaml.safe_load((root / "increments/0001/increment.yaml").read_text())["published"],
            "manifest_sha256": "0" * 64,
        })
        changes = amendment.membership_changes(self.load(), self.artifacts)
        self.assertTrue(any("increment 0001 recorded" in c for c in changes), changes)

    def test_increment_changes_accepts_exactly_the_declared_increment(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        directory = write_increment(root, drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}])
        self.assertTrue(any("accepted" in c for c in amendment.increment_changes(self.load(), 1, self.artifacts)))
        accept(directory)
        self.assertEqual(amendment.increment_changes(self.load(), 1, self.artifacts), [])

        report = {"added": ["N1"], "dropped": ["A2"], "n_analyses_after": 2}
        self.assertEqual(amendment.increment_changes(self.load(), 1, self.artifacts, splice_report=report), [])
        for wrong, fragment in (
            ({**report, "added": ["N1", "Z9"]}, "added"),
            ({**report, "dropped": []}, "dropped"),
            ({**report, "n_analyses_after": 3}, "n_analyses_after"),
        ):
            with self.subTest(fragment=fragment):
                changes = amendment.increment_changes(self.load(), 1, self.artifacts, splice_report=wrong)
                self.assertTrue(any(fragment in c for c in changes), changes)

    def test_increment_changes_refuses_a_fold_through_a_linked_sidecars_directory(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        outside = self.artifacts / "protected-sidecars"
        (root / "sidecars").rename(outside)
        (root / "sidecars").symlink_to(outside, target_is_directory=True)
        before = {path.name: path.read_bytes() for path in outside.iterdir()}

        changes = amendment.increment_changes(self.load(), 1, self.artifacts)

        self.assertEqual({path.name: path.read_bytes() for path in outside.iterdir()}, before)
        self.assertTrue(any("symbolic link" in c and "sidecars" in c for c in changes), changes)

    def test_increment_changes_refuses_an_undeclared_change_beside_it(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        text = (root / "analyses.tsv").read_text()
        (root / "analyses.tsv").write_text(text.replace("\t1000\t", "\t1500\t", 1))
        changes = amendment.increment_changes(self.load(), 1, self.artifacts)
        self.assertTrue(any("membership" in c for c in changes), changes)


def increment_candidate(**changes: Any) -> emitter.IncrementCandidate:
    texts = table_texts([row("N1"), row("R1", excluded="ancestry_not_eur")])
    fields: dict[str, Any] = {
        "store_id": STORE_ID, "reason": "fixture increment", "commands": ("fixtures/generate.py --increment",),
        "analyses_tsv": texts["analyses.tsv"],
        "sidecars": {k.removeprefix("sidecars/"): v for k, v in texts.items() if k.startswith("sidecars/")},
        "generator_version": "sha256:" + "b" * 64,
        "source_snapshot": {"inventory_snapshot_id": "fixture-snapshot-v2"},
        "require_added": ("N1",), "created_at": "2026-11-29T00:00:00Z",
        "selection": ("N1", "R1"),
    }
    fields.update(changes)
    return emitter.IncrementCandidate(**fields)


class TestTheEmitsIncrementMode(IncrementTestCase):
    def tree(self, root: Path) -> dict[str, bytes]:
        return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}

    def test_it_writes_only_the_increment_as_a_candidate(self) -> None:
        root = write_hybrid_bundle(self.registry)
        before = self.tree(root)
        emitted = emitter.emit_increment(increment_candidate(), self.registry)
        self.assertEqual(emitted, root / "increments" / "0001")
        after = self.tree(root)
        self.assertEqual({k: v for k, v in after.items() if not k.startswith("increments/")}, before)
        document = yaml.safe_load((emitted / "increment.yaml").read_text())
        self.assertEqual((document["increment"], document["status"]), (1, "candidate"))
        self.assertEqual(document["generator"]["commands"], ["fixtures/generate.py --increment"])
        self.assertEqual(self.errors(), [])
        staging = self.registry / emitter.STAGING_DIRNAME
        self.assertEqual([p.name for p in staging.iterdir() if not p.name.endswith(".lock")], [])

    def test_it_refuses_and_writes_nothing(self) -> None:
        cases = (
            ("status", lambda: write_hybrid_bundle(self.registry, status="accepted"), increment_candidate(),
             "validated"),
            ("open", lambda: write_increment(write_hybrid_bundle(self.registry), rows=[row("N9")]),
             increment_candidate(), "open increment"),
            ("required", lambda: write_hybrid_bundle(self.registry), increment_candidate(require_added=("R1",)),
             "require_added"),
            ("checksum", lambda: write_hybrid_bundle(self.registry),
             increment_candidate(analyses_tsv=table_texts([row("N1", seed="a"), row("R1", excluded="ancestry_not_eur")])
                                 ["analyses.tsv"].replace(row("N1")["checksum"], row("A1")["checksum"])),
             "checksum"),
        )
        for name, setup, candidate, fragment in cases:
            with self.subTest(name):
                shutil.rmtree(self.registry, ignore_errors=True)
                self.registry.mkdir()
                setup()
                before = self.tree(self.registry / STORE_ID)
                with self.assertRaises(emitter.EmitError) as raised:
                    emitter.emit_increment(candidate, self.registry)
                self.assertIn(fragment, str(raised.exception))
                self.assertEqual(self.tree(self.registry / STORE_ID), before)

    def test_the_command_line_emits_a_rendered_increment_and_a_drop_only_one(self) -> None:
        root = write_hybrid_bundle(self.registry)
        rendered = Path(self._tmp.name) / "rendered"
        write_texts(rendered, table_texts([row("N1")]))
        (rendered / "increment.yaml").write_text(yaml.safe_dump({
            "reason": "fixture", "require_added": ["N1"],
            "source_snapshot": {"inventory_snapshot_id": "fixture-snapshot-v2"},
        }))
        selection = write_selection(Path(self._tmp.name) / "selection.tsv", ["N1"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = emitter.main([STORE_ID, "--increment", "--from", str(rendered), "--command", "render fixture",
                                 "--selection", str(selection), "--registry-root", str(self.registry)])
        self.assertEqual(code, 0, err.getvalue())
        accept(root / "increments" / "0001")
        publish(root, 1, self.artifacts)

        # The erratum's text from a file: `pixi run` refuses an apostrophe on the command line (#647).
        erratum = Path(self._tmp.name) / "erratum.txt"
        erratum.write_text("A1's z is mis-scaled.\n\nIt isn't A2's.\n", encoding="utf-8")
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = emitter.main([STORE_ID, "--increment", "--drop", "A1=z mis-scaled", "--reason", "erratum",
                                 "--defect", "--erratum-issue", "opengwas/opengwasdb-stores#532",
                                 "--erratum-text-file", str(erratum), "--registry-root", str(self.registry)])
        self.assertEqual(code, 0, err.getvalue())
        document = yaml.safe_load((root / "increments" / "0002" / "increment.yaml").read_text())
        self.assertEqual(document["drops"], [{"analysis_id": "A1", "reason": "z mis-scaled", "defect": True}])
        self.assertEqual(document["erratum"]["issue"], "opengwas/opengwasdb-stores#532")
        self.assertEqual(document["erratum"]["text"], "A1's z is mis-scaled.\n\nIt isn't A2's.")
        self.assertFalse((root / "increments" / "0002" / "analyses.tsv").exists())
        self.assertEqual(self.errors(), [])

    def test_the_command_line_refuses_a_rendered_correction_by_its_key_and_writes_nothing(self) -> None:
        # Without this, the import drops the key and emits a correction as an ordinary candidate (#626).
        write_hybrid_bundle(self.registry)
        rendered = Path(self._tmp.name) / "rendered"
        write_texts(rendered, table_texts([row("N1")]))
        selection = write_selection(Path(self._tmp.name) / "selection.tsv", ["N1"])
        for value in (None, [{"analysis_id": "N1", "outcome": "imputation_corrected", "reason": "fix"}]):
            with self.subTest(value=value):
                (rendered / "increment.yaml").write_text(yaml.safe_dump({
                    "reason": "fixture", increment.CORRECTIONS_KEY: value,
                }))
                before = self.tree(self.registry)
                err = io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    code = emitter.main([STORE_ID, "--increment", "--from", str(rendered), "--command", "render",
                                         "--selection", str(selection), "--registry-root", str(self.registry)])
                self.assertNotEqual(code, 0)
                self.assertIn("declares a correction", err.getvalue())
                self.assertEqual(self.tree(self.registry), before)

    def test_generate_candidate_selects_only_unseen_analyses(self) -> None:
        root = write_hybrid_bundle(self.registry)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        seen = generate_candidate.registered_analysis_ids(self.load())
        self.assertEqual(seen, {"A1", "A2", "X1", "N1", "R1"})


class AttestationTestCase(IncrementTestCase):
    """A published release's records, an open increment, and the writer's command line."""

    def setUp(self) -> None:
        super().setUp()
        self.root = write_hybrid_bundle(self.registry)
        build = yaml.safe_load((self.root / "build.yaml").read_text())
        build["indexed_subsets"] = [{
            "name": "hm3", "resource_id": "hapmap3-hg38", "variant_list": "/data/hm3.txt",
            "reference_assembly": "GRCh38", "checksum": "a" * 64, "options": {"overflow-only": "skip"},
        }]
        (self.root / "build.yaml").write_text(yaml.safe_dump(build))
        materialise_work(self.root, self.artifacts)
        write_increment(self.root)
        records = paths.records_dir(STORE_ID, root=self.artifacts)
        records.mkdir(parents=True)
        self.write_record("build", ["opengwasdb", "build-hybrid", "work/analyses.tsv", "store.partial",
                                    "--variant-reference", "/data/ref/EUR-variants.txt.gz",
                                    "--on-rsid-conflict", "drop", "--source-assembly", "hg38"])
        self.write_record("complete", ["opengwasdb", "complete-hybrid", "a", "b", "--ld-panel", "/data/ld",
                                       "--ancestry", "EUR"])
        self.write_record("completion-indexed-subset-hm3", [
            "opengwasdb", "build-indexed-subset", "store", "--name", "hm3",
            "--variant-list", "/data/hm3.txt", "--overflow-only", "skip"])
        validation = yaml.safe_load((self.root / "validation.yaml").read_text())
        validation["observed"] = {"rsid_conflicts": {"policy": "drop", "n_keys": 1, "n_variants": 1}}
        (self.root / "validation.yaml").write_text(yaml.safe_dump(validation))

    def write_record(self, step: str, argv: list[str]) -> None:
        path = paths.record_path(STORE_ID, step, root=self.artifacts)
        path.write_text(json.dumps({"step": step, "store_id": STORE_ID, "argv": argv, "planned_argv": argv,
                                    "success": True, "start_time": "2026-11-01T00:00:00Z"}))

    def run_writer(self, *extra: str) -> tuple[int, str]:
        err = io.StringIO()
        argv = [STORE_ID, "--increment", "1", "--registry-root", str(self.registry),
                "--artifact-root", str(self.artifacts), *extra]
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = source_record.main(argv)
        return code, err.getvalue()

    ATTESTED = ("--attested-by", "Owner Name", "--variant-reference-sha256", SHA_VR,
                "--ld-panel-digest", "ldpanel:" + "e" * 64)

    def written(self) -> dict[str, Any]:
        return json.loads((self.root / "increments/0001" / increment.SOURCE_RECORD_FILE).read_text())



class TestTheAttestationWriter(AttestationTestCase):
    def test_it_writes_the_attestation_from_the_records_and_the_owners_digests(self) -> None:
        code, err = self.run_writer(*self.ATTESTED)
        self.assertEqual(code, 0, err)
        record = self.written()
        self.assertEqual(record["rsid_conflict_policy"], "drop")
        self.assertEqual(record["source_assembly"], "hg38")
        self.assertIsNone(record["reference_panel_sha256"])
        self.assertEqual(record["variant_reference_sha256"], SHA_VR)
        self.assertEqual(record["indexed_subsets"], {"hm3": {"variant_list_path": "/data/hm3.txt",
                                                              "overflow_only": "skip"}})
        self.assertEqual(record["attested_by"], "Owner Name")
        self.assertIn("owner attestation", record["evidence"]["ld_panel_digest"])
        accept(self.root / "increments/0001")
        self.assertEqual(self.errors(), [])

    def test_it_refuses_without_the_owners_attestation(self) -> None:
        for missing in ("--attested-by", "--variant-reference-sha256", "--ld-panel-digest"):
            with self.subTest(missing=missing):
                index = self.ATTESTED.index(missing)
                args = [*self.ATTESTED[:index], *self.ATTESTED[index + 2:]]
                code, err = self.run_writer(*args)
                self.assertEqual(code, 1)
                self.assertIn(missing, err)
                self.assertFalse((self.root / "increments/0001" / increment.SOURCE_RECORD_FILE).exists())

    def test_it_refuses_records_that_disagree_or_rows_of_another_assembly(self) -> None:
        validation = yaml.safe_load((self.root / "validation.yaml").read_text())
        validation["observed"]["rsid_conflicts"]["policy"] = "refuse"
        (self.root / "validation.yaml").write_text(yaml.safe_dump(validation))
        code, err = self.run_writer(*self.ATTESTED)
        self.assertEqual(code, 1)
        self.assertIn("rsID policy disagrees", err)

        validation["observed"]["rsid_conflicts"]["policy"] = "drop"
        (self.root / "validation.yaml").write_text(yaml.safe_dump(validation))
        derived = paths.build_manifest_path(STORE_ID, root=self.artifacts)
        derived.write_text(derived.read_text().replace("GRCh38", "GRCh37", 1))
        code, err = self.run_writer(*self.ATTESTED)
        self.assertEqual(code, 1)
        self.assertIn("assembly", err)

    def test_a_build_that_took_a_reference_panel_needs_its_attested_digest(self) -> None:
        argv = json.loads(paths.record_path(STORE_ID, "build", root=self.artifacts).read_text())["argv"]
        self.write_record("build", [*argv, "--reference-panel", "/data/panel.tsv"])
        code, err = self.run_writer(*self.ATTESTED)
        self.assertEqual(code, 1)
        self.assertIn("--reference-panel-sha256", err)
        code, err = self.run_writer(*self.ATTESTED, "--reference-panel-sha256", "f" * 64)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.written()["reference_panel_sha256"], "f" * 64)

    def test_it_writes_only_into_a_candidate_increment(self) -> None:
        accept(self.root / "increments/0001")
        code, err = self.run_writer(*self.ATTESTED)
        self.assertEqual(code, 1)
        self.assertIn("candidate", err)


class TestRoundTwoFindings(IncrementTestCase):
    """Review round 2 of #546: owners, loud absence, lifecycle, sidecars, baseline after a rebuild."""

    def test_a_malformed_exclusion_flag_refuses_rather_than_admits(self) -> None:
        root = write_hybrid_bundle(self.registry)
        text = (root / "analyses.tsv").read_text().splitlines()
        text[1] = text[1][: text[1].rfind("\t")] + "\tyes"
        (root / "analyses.tsv").write_text("\n".join(text) + "\n")
        write_increment(root, rows=[], drops=[{"analysis_id": "A1", "reason": "fixture", "defect": False}])
        errors = self.errors()
        self.assertTrue(any(e.startswith("increments") and "exclude_from_build" in e for e in errors), errors)

    def test_the_emit_refuses_by_the_contracts_own_eligibility_predicate(self) -> None:
        write_hybrid_bundle(self.registry, layout="dense")
        with self.assertRaises(emitter.EmitError) as raised:
            emitter.emit_increment(increment_candidate(), self.registry)
        self.assertIn(increment.eligibility_errors(self.load())[0], str(raised.exception))

    def test_a_header_only_analyses_tsv_without_drops_refuses(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        header = (directory / "analyses.tsv").read_text().splitlines()[0]
        (directory / "analyses.tsv").write_text(header + "\n")
        shutil.rmtree(directory / "sidecars")
        self.assert_refused("analyses.tsv has no rows")

    def test_ancestry_rows_with_blank_evidence_refuse(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        (directory / "sidecars" / "ancestry.tsv").write_text("analysis_id\tassigned_ancestry\nN1\tEUR\nR1\t\n")
        self.assert_refused("'R1' has blank ancestry evidence")

    def test_a_source_record_with_empty_evidence_or_malformed_digests_refuses(self) -> None:
        for change, fragment in (
            ({"evidence": {}}, "evidence"),
            ({"variant_reference_sha256": ""}, "variant_reference_sha256"),
            ({"ld_panel_digest": ["a", "b"]}, "ld_panel_digest"),
            ({"reference_panel_sha256": "short"}, "reference_panel_sha256"),
        ):
            with self.subTest(fragment=fragment):
                shutil.rmtree(self.registry / STORE_ID, ignore_errors=True)
                root = write_hybrid_bundle(self.registry)
                directory = write_increment(root)
                (directory / increment.SOURCE_RECORD_FILE).write_text(json.dumps({**SOURCE_RECORD, **change}))
                accept(directory)
                self.assert_refused(fragment)

    def test_a_report_must_list_added_and_dropped(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        for report in ({"dropped": [], "n_analyses_after": 3}, {"added": ["N1"], "n_analyses_after": 3}):
            with self.subTest(report=report):
                changes = amendment.increment_changes(self.load(), 1, self.artifacts, splice_report=report)
                self.assertTrue(any("must list" in c for c in changes), changes)

    def test_an_unreadable_published_declaration_refuses_the_membership_check(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        (root / "increments/0001/increment.yaml").write_text("published: [unclosed\n")
        changes = amendment.membership_changes(self.load(), self.artifacts)
        self.assertTrue(any("increments/0001" in c for c in changes), changes)

    def test_bundle_check_holds_increment_transitions_against_the_previous_bundle(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        previous_registry = Path(self._tmp.name) / "previous"
        shutil.copytree(self.registry, previous_registry)
        previous = bundle.load(STORE_ID, registry_root=previous_registry)
        edit_increment(root / "increments/0001", status="accepted", published=None)
        errors = list(bundle.check(self.load(), previous_status=previous, registry_root=self.registry))
        self.assertTrue(any("'published' to 'accepted'" in e for e in errors), errors)
        shutil.rmtree(root / "increments/0001")
        errors = list(bundle.check(self.load(), previous_status=previous, registry_root=self.registry))
        self.assertTrue(any("increment 0001" in e and "removed" in e for e in errors), errors)

    def test_an_added_row_needs_its_quality_check_and_exclusion_rows(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root)
        (directory / "sidecars" / "quality_checks.tsv").unlink()
        self.assert_refused("sidecars/quality_checks.tsv")
        shutil.rmtree(root / "increments")
        directory = write_increment(root)
        (directory / "sidecars" / "exclusions.tsv").unlink()
        self.assert_refused("sidecars/exclusions.tsv")

    def test_folded_rows_keep_increment_order_across_increments(self) -> None:
        root = write_hybrid_bundle(self.registry)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        accept(write_increment(root, 2, rows=[row("N2")]))
        publish(root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])
        lines = (root / "analyses.tsv").read_text().splitlines()
        n1 = next(i for i, line in enumerate(lines) if "\tN1\t" in line)
        n2 = next(i for i, line in enumerate(lines) if "\tN2\t" in line)
        lines[n1], lines[n2] = lines[n2], lines[n1]
        (root / "analyses.tsv").write_text("\n".join(lines) + "\n")
        self.assert_refused("after the rows of every earlier increment")

    def test_source_readiness_stays_with_the_increment(self) -> None:
        root = write_hybrid_bundle(self.registry)
        (root / "sidecars" / "source_readiness.tsv").write_text("analysis_id\treadiness_status\nA1\tok\n")
        directory = write_increment(root)
        (directory / "sidecars" / "source_readiness.tsv").write_text("analysis_id\treadiness_status\nN1\tok\n")
        accept(directory)
        self.assertNotIn("sidecars/source_readiness.tsv", increment.fold(self.load(), 1))

    def test_a_forced_rebuild_starts_the_baseline_again(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root))
        publish(root, 1, self.artifacts)
        rows = [row("A1"), row("A2"), row("X1", excluded="no_build_eligible_rows"), row("N1"),
                row("R1", excluded="ancestry_not_eur"), row("H1")]
        texts = table_texts(rows)
        write_texts(root, texts)
        forced_rebuild(root, self.artifacts)
        self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])

    def test_a_hand_edited_reason_on_an_excluded_row_refuses(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        text = (root / "analyses.tsv").read_text()
        (root / "analyses.tsv").write_text(text.replace("excluded: no_build_eligible_rows: fixture",
                                                        "excluded: no_build_eligible_rows: edited"))
        changes = amendment.membership_changes(self.load(), self.artifacts)
        self.assertTrue(any("'X1' exclusion reason changed" in c for c in changes), changes)

    def test_the_selection_file_is_reconciled_exactly(self) -> None:
        root = write_hybrid_bundle(self.registry)
        before = sorted(p.name for p in root.rglob("*"))
        for listed, fragment in ((["N1"], "not listed"), (["N1", "R1", "M9"], "listed but not")):
            with self.subTest(listed=listed):
                with self.assertRaises(emitter.EmitError) as raised:
                    emitter.emit_increment(increment_candidate(selection=tuple(listed)), self.registry)
                self.assertIn(fragment, str(raised.exception))
                self.assertEqual(sorted(p.name for p in root.rglob("*")), before)
        emitted = emitter.emit_increment(increment_candidate(selection=("N1", "R1")), self.registry)
        document = yaml.safe_load((emitted / "increment.yaml").read_text())
        self.assertEqual(document["selection"]["n"], 2)

    def test_read_selection_takes_the_joiners_shape_and_refuses_blank_or_duplicate_ids(self) -> None:
        path = write_selection(Path(self._tmp.name) / "joiners.tsv", ["GCST1", "GCST2"])
        self.assertEqual(emitter.read_selection(path), ("GCST1", "GCST2"))
        for ids in (["GCST1", "GCST1"], ["GCST1", ""]):
            with self.subTest(ids=ids):
                write_selection(path, ids)
                with self.assertRaises(emitter.EmitError):
                    emitter.read_selection(path)


class TestTheAttestationWriterRoundTwo(AttestationTestCase):
    """Review round 2: the register's atomic writer, and loud absence in the records."""

    def test_it_writes_through_the_registers_atomic_writer(self) -> None:
        from unittest import mock
        from ogstores import register
        with mock.patch.object(register, "write_text_atomically", wraps=register.write_text_atomically) as writer:
            code, err = self.run_writer(*self.ATTESTED)
        self.assertEqual(code, 0, err)
        self.assertEqual(writer.call_count, 1)

    def test_a_blank_source_genome_build_refuses(self) -> None:
        derived = paths.build_manifest_path(STORE_ID, root=self.artifacts)
        derived.write_text(derived.read_text().replace("GRCh38", "", 1))
        code, err = self.run_writer(*self.ATTESTED)
        self.assertEqual(code, 1)
        self.assertIn("blank source_genome_build", err)

    def test_a_declared_indexed_subset_without_its_record_refuses(self) -> None:
        paths.record_path(STORE_ID, "completion-indexed-subset-hm3", root=self.artifacts).unlink()
        code, err = self.run_writer(*self.ATTESTED)
        self.assertEqual(code, 1)
        self.assertIn("completion-indexed-subset-hm3", err)


class TestAnIncrementWithNeitherDeclarationIsUnchanged(IncrementTestCase):
    """An Increment that neither replaces nor re-admits is read, digested and emitted as before (#643)."""

    def test_its_acceptance_digest_is_the_one_it_had(self) -> None:
        root = write_hybrid_bundle(self.registry)
        directory = write_increment(root, drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}])
        # Computed on 6ea25bd9, before replacements and re-admissions existed.
        self.assertEqual(increment.content_sha256(directory),
                         "95bd63c7197e599063ef68e0887d158e8089e9a342e369a12891ff066807791e")
        self.assertEqual(self.errors(), [])

    def test_the_emit_writes_the_bytes_it_wrote(self) -> None:
        write_hybrid_bundle(self.registry)
        emitted = emitter.emit_increment(increment_candidate(), self.registry)
        self.assertEqual(increment.content_sha256(emitted),
                         "73713c5490b47e49bf9921a2ba8245bffded76ab52e93c575278d6703d556838")
        self.assertEqual(sorted(p.name for p in emitted.iterdir()), ["analyses.tsv", "increment.yaml", "sidecars"])


#: OGS-00011's case (#643, ADR 0046 §8, §11): A1 is replaced, X1 re-admitted, N1 added and A2 dropped.
FAULT = {"fault": "SE rounded to two figures in the source; repaired from beta and P (ADR 0046 §9)",
         "issue": "opengwas/opengwasdb-stores#643", "repaired": ["checksum"]}
CHANGE = {"changed": "the EUR panel's frequencies stand in for the missing EAF (ADR 0046 §8)",
          "evidence": "opengwas/opengwasdb-stores#640"}
ERRATUM = {"issue": "opengwas/opengwasdb-stores#643", "text": "A1's SE was rounded by its source"}


def repaired(analysis_id: str, **changes: str) -> dict[str, str]:
    """`analysis_id`'s row from a repaired source: a new file and checksum, the same Analysis."""
    return {**row(analysis_id, seed="repaired"), "source_file": f"/data/repaired/{analysis_id}.tsv", **changes}


def write_mixed_increment(root: Path, *, rows: list[dict[str, str]] | None = None,
                          replacements: list[dict[str, Any]] | None = None,
                          readmissions: list[dict[str, Any]] | None = None,
                          drops: list[dict[str, Any]] | None = None, superseded: bool = True,
                          number: int = 1, **declaration: Any) -> Path:
    """An increment that adds N1, replaces A1, re-admits X1 and drops A2, with its superseded rows kept."""
    declaration.setdefault("erratum", ERRATUM)
    directory = write_increment(
        root, number, rows=rows if rows is not None else [row("N1"), repaired("A1"), repaired("X1")],
        drops=drops if drops is not None else [
            {"analysis_id": "A2", "reason": "P is a joint test (joint_2df), not the 1-df Wald test", "defect": True}],
        replacements=replacements if replacements is not None else [{**FAULT, "analysis_ids": ["A1"]}],
        readmissions=readmissions if readmissions is not None else [{**CHANGE, "analysis_ids": ["X1"]}],
        qc_result="passed", ancestry="EUR", **declaration,
    )
    if superseded:
        b = bundle.load(root.name, registry_root=root.parent)
        write_texts(directory, increment.superseded(b, increment.get(b, number)))
    return directory


class TestReplacementsAndReadmissions(IncrementTestCase):
    """`bundle-check` on an increment that replaces, re-admits, adds and drops (ADR 0046 §8, §11; #643)."""

    def setUp(self) -> None:
        super().setUp()
        self.root = write_hybrid_bundle(self.registry, rows=[
            row("A1"), row("A2"), row("A3"), row("X1", excluded="no_build_eligible_rows"),
            row("X2", excluded="ancestry_unassigned"),
        ])

    def test_an_increment_that_adds_replaces_readmits_and_drops_is_accepted(self) -> None:
        directory = write_mixed_increment(self.root)
        self.assertTrue((directory / "superseded" / "analyses.tsv").is_file())
        self.assertEqual(self.errors(), [])
        accept(directory)
        self.assertEqual(self.errors(), [])
        reviewed = yaml.safe_load((directory / increment.INCREMENT_FILE).read_text())["acceptance"]["reviewed_analysis_ids"]
        self.assertEqual(reviewed, ["A1", "A2", "N1", "X1"])

    def test_the_superseded_rows_are_the_bundles_rows_as_they_stand(self) -> None:
        directory = write_mixed_increment(self.root)
        kept = read_rows(directory / "superseded" / "analyses.tsv")
        self.assertEqual([(r["analysis_id"], r["source_file"]) for r in kept],
                         [("A1", "/data/source/A1.tsv"), ("X1", "/data/source/X1.tsv")])
        self.assertEqual([r["analysis_id"] for r in read_rows(directory / "superseded/sidecars/exclusions.tsv")],
                         ["X1"])
        (directory / "superseded" / "analyses.tsv").write_text(
            (directory / "superseded" / "analyses.tsv").read_text().replace("/data/source/A1.tsv", "/elsewhere"))
        self.assert_refused("superseded/analyses.tsv is not the bundle's row for 'A1'")
        shutil.rmtree(directory / "superseded")
        self.assert_refused("keeps no superseded/analyses.tsv")

    def test_each_refusal_is_named(self) -> None:
        cases = (
            ("an undeclared held id", dict(replacements=[], readmissions=[]),
             "analysis_id 'A1' is already in the bundle"),
            ("a replacement of an excluded row", dict(
                rows=[row("N1"), repaired("X2")], replacements=[{**FAULT, "analysis_ids": ["X2"]}], readmissions=[]),
             "replaces 'X2', which the bundle does not admit"),
            ("a replacement of an id the bundle never held", dict(
                rows=[row("N1"), repaired("Z9")],
                replacements=[{**FAULT, "analysis_ids": ["Z9"]}], readmissions=[]),
             "replaces 'Z9', which the bundle does not hold; a new id is an add"),
            ("a re-admission of an admitted row", dict(
                rows=[row("N1"), repaired("A1")], replacements=[], readmissions=[{**CHANGE, "analysis_ids": ["A1"]}]),
             "re-admits 'A1', which the bundle admits"),
            ("a declaration with no row", dict(rows=[row("N1"), repaired("A1")]),
             "declares 'X1' but carries no row for it"),
            ("a replacement refused at resolution", dict(
                rows=[row("N1"), repaired("A1", inclusion_reason="excluded: ancestry_not_eur: fixture",
                                           exclude_from_build="true"), repaired("X1")]),
             "the replacement of 'A1' is refused at resolution"),
            ("a re-admission refused again", dict(
                rows=[row("N1"), repaired("A1"), repaired("X1", inclusion_reason="excluded: ancestry_not_eur: f",
                                                           exclude_from_build="true")]),
             "the re-admission of 'X1' is refused at resolution"),
            ("a changed sample", dict(rows=[row("N1"), repaired("A1", sample_size="2000"), repaired("X1")]),
             "the replacement of 'A1' changes sample_size with no corrected case count"),
            ("a changed sample scope", dict(
                rows=[row("N1"), repaired("A1", sample_size_scope="study_level"), repaired("X1")]),
             "the replacement of 'A1' changes sample_size_scope (sample)"),
            ("a replacement that changes no build input", dict(rows=[row("N1"), row("A1"), repaired("X1")]),
             "the replacement of 'A1' changes none of its build inputs"),
            ("a named input left unchanged", dict(
                replacements=[{**FAULT, "repaired": ["checksum", "stored_effect_scale"], "analysis_ids": ["A1"]}]),
             "the replacement of 'A1' names stored_effect_scale in `repaired`, but leaves it unchanged"),
            ("a changed input it does not name", dict(
                rows=[row("N1"), repaired("A1", stored_effect_scale="log_or"), repaired("X1")]),
             "the replacement of 'A1' changes stored_effect_scale, a build input its declaration does not name "
             "in `repaired`"),
            ("a repair naming no build input", dict(
                replacements=[{**FAULT, "repaired": ["license"], "analysis_ids": ["A1"]}]),
             "`repaired` names 'license', which is not a build input"),
            ("a repair naming nothing", dict(replacements=[{**FAULT, "repaired": [], "analysis_ids": ["A1"]}]),
             "a replacement names no build input in `repaired` and moves no filter in `moved_filters`"),
            ("a changed column off the list", dict(
                rows=[row("N1"), repaired("A1", source_genome_build="GRCh37"), repaired("X1")]),
             "changes source_genome_build, which is not on the list of columns a replacement may change"),
            ("a replaced id also dropped", dict(drops=[{"analysis_id": "A1", "reason": "x", "defect": False}]),
             "declares 'A1' both a replacement and a drop"),
            ("an id declared twice", dict(readmissions=[{**CHANGE, "analysis_ids": ["X1", "A1"]}]),
             "declares 'A1' twice"),
            ("a replacement with no fault", dict(
                replacements=[{"issue": "#643", "repaired": ["checksum"], "analysis_ids": ["A1"]}]),
             "each replacement needs `fault`, `issue`, `repaired` and `analysis_ids`"),
            ("a re-admission with no evidence", dict(readmissions=[{"changed": "x", "analysis_ids": ["X1"]}]),
             "each re-admission needs `changed`, `evidence` and `analysis_ids`"),
            ("a replacement with no erratum", dict(erratum=None, drops=[]),
             "every replacement is listed in a Release Erratum"),
        )
        for name, changes, fragment in cases:
            with self.subTest(name):
                shutil.rmtree(self.root / "increments", ignore_errors=True)
                write_mixed_increment(self.root, superseded=False, **changes)
                self.assert_refused(fragment)

    def test_a_failed_quality_check_on_a_replacement_or_readmission_is_refused_by_id(self) -> None:
        # Another renderer may leave a failed check on a row it admits; bundle-check refuses it.
        directory = write_mixed_increment(self.root)
        qc = directory / "sidecars" / "quality_checks.tsv"
        lines = qc.read_text().splitlines()
        lines = [line.replace("\tpassed\ttrue", "\tfailed\ttrue") if line.split("\t")[0] in {"A1", "X1"} else line
                 for line in lines]
        qc.write_text("\n".join(lines) + "\n")
        self.assert_refused("the replacement of 'A1' is admitted, but its Quality Check eaf_orientation failed")
        self.assert_refused("the re-admission of 'X1' is admitted, but its Quality Check eaf_orientation failed")

    def counted_bundle(self) -> tuple[str, ...]:
        """The bundle with count and filter columns: A1 a total N, A2 case-control, both MAF-filtered."""
        columns = (*COLUMNS, "n_cases", "n_controls", "maf_threshold", "info_score_threshold")
        shutil.rmtree(self.root)
        none = {"maf_threshold": "NaN", "info_score_threshold": "NaN"}
        maf = {**none, "maf_threshold": "0.005"}
        self.root = write_hybrid_bundle(self.registry, columns=columns, rows=[
            {**row("A1"), **maf}, {**row("A2"), "sample_size_kind": "case_control", "n_cases": "100",
                                   "n_controls": "900", **maf},
            {**row("A3"), **none}, {**row("X1", excluded="no_build_eligible_rows"), **none},
            {**row("X2", excluded="ancestry_unassigned"), **none},
        ])
        return columns

    def replace(self, analysis_id: str, repaired_inputs: list[str], columns: tuple[str, ...],
                **entry: Any) -> None:
        shutil.rmtree(self.root / "increments", ignore_errors=True)
        held = {r["analysis_id"]: r for r in read_rows(self.root / "analyses.tsv")}
        changes = entry.pop("changes")
        new = {**held[analysis_id], "checksum": "f" * 64, "source_file": f"/data/repaired/{analysis_id}.tsv",
               **changes}
        directory = write_increment(self.root, rows=[new], columns=columns, erratum=ERRATUM, replacements=[
            {**FAULT, "repaired": ["checksum", *repaired_inputs], "analysis_ids": [analysis_id], **entry}])
        b = self.load()
        write_texts(directory, increment.superseded(b, increment.get(b, 1)))

    def test_case_counts_change_only_as_counts_and_a_total_only_as_their_sum(self) -> None:
        columns = self.counted_bundle()
        accepted = (
            ("a total N read as case-control from its counts (Wen)", "A1",
             ["sample_size_kind", "n_cases", "n_controls", "stored_effect_scale", "original_effect_scale"],
             {"sample_size_kind": "case_control", "n_cases": "80", "n_controls": "920",
              "stored_effect_scale": "log_or", "original_effect_scale": "log_or"}),
            ("a corrected count with the total its counts sum to", "A2", ["n_cases", "sample_size"],
             {"n_cases": "120", "sample_size": "1020"}),
        )
        for name, analysis_id, inputs, changes in accepted:
            with self.subTest(name):
                self.replace(analysis_id, inputs, columns, changes=changes)
                self.assertEqual(self.errors(), [])
        refused = (
            ("a total that is not the counts' sum", "A2", ["n_cases", "sample_size"],
             {"n_cases": "120", "sample_size": "1100"},
             "the replacement of 'A2' changes sample_size to '1100', which is not its case counts' sum "
             "(n_cases + n_controls = 1020)"),
            ("a total changed with no count corrected", "A2", ["sample_size"], {"sample_size": "1200"},
             "the replacement of 'A2' changes sample_size with no corrected case count"),
            ("a total N read as an effective N", "A1", ["sample_size_kind"], {"sample_size_kind": "effective"},
             "the replacement of 'A1' changes sample_size_kind to 'effective' with no corrected case count"),
        )
        for name, analysis_id, inputs, changes, fragment in refused:
            with self.subTest(name):
                self.replace(analysis_id, inputs, columns, changes=changes)
                self.assert_refused(fragment)

    def test_a_repair_keeps_its_resolved_filters(self) -> None:
        columns = self.counted_bundle()
        self.replace("A1", [], columns, changes={"maf_threshold": "0.01"})
        self.assert_refused("the replacement of 'A1' changes maf_threshold from '0.005' to '0.01': a repair keeps "
                            "the resolved filter")
        self.replace("A1", [], columns, changes={"maf_threshold": "NaN"})
        self.assert_refused("the replacement of 'A1' changes whether its maf_threshold filter applies ('0.005' to "
                            "'NaN'); its declaration's `filter_evidence` says why")
        self.replace("A1", [], columns, changes={"maf_threshold": "NaN"},
                     filter_evidence="the repaired source reports no allele frequency, so no MAF floor applies")
        self.assertEqual(self.errors(), [])

    def test_a_reviewed_floor_moves_only_upwards_and_only_as_declared(self) -> None:
        """The owner's decision of 27 December 2026 (MAGIC, #643): GCST90002232 and 244 keep their published
        source and take a 1% floor. A replacement that changes no build input but moves a floor the declaration
        names, upwards, with its reason, is that change; anything else about the floor is refused."""
        columns = self.counted_bundle()
        why = "owner, 27 December 2026: 1000 Genomes frequencies, a 1% observed floor"

        def published_source(changes: dict, **entry: Any) -> None:
            """A replacement row on the published source and scale, the declaration naming no repair."""
            shutil.rmtree(self.root / "increments", ignore_errors=True)
            held = {r["analysis_id"]: r for r in read_rows(self.root / "analyses.tsv")}
            directory = write_increment(self.root, rows=[{**held["A1"], **changes}], columns=columns,
                                        erratum=ERRATUM, replacements=[
                                            {**FAULT, "repaired": [], "analysis_ids": ["A1"], **entry}])
            b = self.load()
            write_texts(directory, increment.superseded(b, increment.get(b, 1)))

        published_source({"maf_threshold": "0.01"}, moved_filters={"maf_threshold": "0.01"}, filter_evidence=why)
        self.assertEqual(self.errors(), [])
        for changes, entry, fragment in (
            ({"maf_threshold": "0.001"}, dict(moved_filters={"maf_threshold": "0.001"}, filter_evidence=why),
             "moves maf_threshold from '0.005' down to '0.001': a reviewed floor moves only upwards"),
            ({"maf_threshold": "0.02"}, dict(moved_filters={"maf_threshold": "0.01"}, filter_evidence=why),
             "moves maf_threshold to '0.02', not the '0.01' its `moved_filters` declares"),
            ({}, dict(moved_filters={"maf_threshold": "0.01"}, filter_evidence=why),
             "declares maf_threshold moved to '0.01' in `moved_filters`, but its row keeps '0.005'"),
            ({"maf_threshold": "0.01"}, dict(moved_filters={"maf_threshold": "0.01"}),
             "a replacement that moves a filter says why in `filter_evidence`"),
            ({"maf_threshold": "0.01"}, {}, "names no build input in `repaired` and moves no filter"),
            ({"maf_threshold": "0.01"}, dict(moved_filters={"sample_size": "0.01"}, filter_evidence=why),
             "`moved_filters` names 'sample_size', which is not a resolved filter"),
            # A declared rise that removes the floor instead (F2 review: a stale --replacements row and a
            # MAF exemption rendered NaN in place of 0.005 on the same checksum).
            ({"maf_threshold": "NaN"}, dict(moved_filters={"maf_threshold": "0.01"}, filter_evidence=why),
             "its row goes from '0.005' to 'NaN': a blank or NaN floor is no filter at all"),
            ({"maf_threshold": ""}, dict(moved_filters={"maf_threshold": "0.01"}, filter_evidence=why),
             "its row goes from '0.005' to '': a blank or NaN floor is no filter at all"),
            ({"maf_threshold": "inf"}, dict(moved_filters={"maf_threshold": "inf"}, filter_evidence=why),
             "`moved_filters` gives maf_threshold 'inf', which is not a floor"),
        ):
            with self.subTest(fragment=fragment):
                published_source(changes, **entry)
                self.assert_refused(fragment)
        # Nor from no floor: a published NaN is no number to rise from.
        published = self.root / "analyses.tsv"
        rows = read_rows(published)
        published.write_text(tsv(list(rows[0]), [{**r, "maf_threshold": "NaN"} if r["analysis_id"] == "A1" else r
                                                 for r in rows]), encoding="utf-8")
        published_source({"maf_threshold": "0.01"}, moved_filters={"maf_threshold": "0.01"}, filter_evidence=why)
        self.assert_refused("its row goes from 'NaN' to '0.01': a blank or NaN floor is no filter at all")

    def test_eaf_source_is_set_by_a_readmission_and_never_changed_by_a_replacement(self) -> None:
        columns = (*COLUMNS, "eaf_source")
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, columns=columns, rows=[
            {**row("A1"), "eaf_source": "study"}, row("A2"), row("A3"),
            row("X1", excluded="no_build_eligible_rows"), row("X2", excluded="ancestry_unassigned"),
        ])
        set_by_readmission = [row("N1"), {**repaired("A1"), "eaf_source": "study"},
                              {**repaired("X1"), "eaf_source": "reference_panel"}]
        write_mixed_increment(self.root, rows=set_by_readmission, columns=columns)
        self.assertEqual(self.errors(), [])
        shutil.rmtree(self.root / "increments")
        write_mixed_increment(self.root, superseded=False, columns=columns, rows=[
            row("N1"), {**repaired("A1"), "eaf_source": "reference_panel"}, repaired("X1")])
        self.assert_refused("the replacement of 'A1' changes eaf_source, where its EAF comes from: a "
                            "replacement keeps it, and only a re-admission sets it")

    def test_eaf_source_enters_a_bundle_without_it_blank_for_its_older_rows(self) -> None:
        """OGS-00011 has no `eaf_source`; its first panel-frequency re-admission adds it (ADR 0123: blank is `study`)."""
        accept(write_increment(self.root, rows=[row("N0")]))
        publish(self.root, 1, self.artifacts)
        columns = (*COLUMNS, "eaf_source")
        first_use = write_mixed_increment(self.root, number=2, columns=columns, rows=[
            row("N1"), {**repaired("A1"), "eaf_source": "study"}, {**repaired("X1"), "eaf_source": "reference_panel"},
        ])
        self.assertEqual(self.errors(), [])
        accept(first_use)
        publish(self.root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])
        rows = read_rows(self.root / "analyses.tsv")
        self.assertEqual(list(rows[0])[-1], "eaf_source")
        self.assertEqual({r["analysis_id"]: r["eaf_source"] for r in rows}, {
            "A2": "", "A3": "", "X2": "", "N0": "", "N1": "", "A1": "study", "X1": "reference_panel",
        })
        write_increment(self.root, 3, rows=[row("N2")])
        self.assert_refused("increment 0003: analyses.tsv columns are not the bundle's columns in the bundle's order")

    def test_eaf_source_first_use_is_its_last_column_and_a_replacement_leaves_it_blank(self) -> None:
        moved = ("analysis_index", "eaf_source", *COLUMNS[1:])
        write_mixed_increment(self.root, columns=moved, rows=[row("N1"), repaired("A1"), repaired("X1")])
        self.assert_refused("increment 0001: analyses.tsv columns are not the bundle's columns in the bundle's order")
        shutil.rmtree(self.root / "increments")
        write_mixed_increment(self.root, superseded=False, columns=(*COLUMNS, "eaf_source"), rows=[
            row("N1"), {**repaired("A1"), "eaf_source": "reference_panel"}, repaired("X1")])
        self.assert_refused("the replacement of 'A1' changes eaf_source")

    def test_a_replacement_may_state_the_p_value_test_a_blank_one_means_and_no_other(self) -> None:
        for test, refused in (("wald_1df", False), ("joint_2df", True)):
            with self.subTest(test=test):
                shutil.rmtree(self.root / "increments", ignore_errors=True)
                write_mixed_increment(self.root, superseded=False, columns=(*COLUMNS, "p_value_test"), rows=[
                    row("N1"), {**repaired("A1"), "p_value_test": test}, repaired("X1")])
                found = [error for error in self.errors() if "p_value_test" in error]
                self.assertEqual(bool(found), refused, found)

    def licence_tables(self, licences: dict[str, str]) -> Path:
        """The GWAS Catalog's licence table, under the registry's repository, giving each study `licences`."""
        from ogstores import licences as licence_tables

        directory = licence_tables.directory_of_registry(self.registry)
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copy(licence_tables.directory(Path(__file__).resolve().parents[2]) / licence_tables.TERMS_FILE, directory)
        (directory / licence_tables.COLLECTIONS_FILE).write_text(
            "source_collection_id\tblanket_license\tnote\n"
            f"gwas-catalog-ssf\t{BLANKET_LICENCE}\tThe text the release configs wrote before #647.\n")
        terms = licence_tables.read_terms(directory / licence_tables.TERMS_FILE)
        licence_tables.write_study_table(directory / "gwas-catalog-ssf.tsv", [
            licence_tables.StudyLicence(
                study, licence, terms[licence].url, f"https://example.org/{study}", "2026-12-28",
                terms[licence].commercial_use, terms[licence].share_adaptations, "", "")
            for study, licence in licences.items()])
        return directory / "gwas-catalog-ssf.tsv"

    def test_a_replacement_takes_its_studys_licence_from_its_collection_table(self) -> None:
        """The row was wrong, the study is the same: the orchestrator's ruling of 28 December 2026 (ADR 0046 §11)."""
        import subprocess

        columns = (*COLUMNS, "license")
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, columns=columns, rows=[
            {**row("A1"), "license": BLANKET_LICENCE}, {**row("A2"), "license": BLANKET_LICENCE},
            {**row("X1", excluded="no_build_eligible_rows"), "license": BLANKET_LICENCE}])
        self.licence_tables({"A1": "CC0-1.0", "A2": "CC0-1.0", "X1": "CC0-1.0", "N1": "CC0-1.0"})

        def write(a1: dict[str, str]) -> None:
            shutil.rmtree(self.root / "increments", ignore_errors=True)
            write_mixed_increment(self.root, columns=columns, rows=[
                {**row("N1"), "license": "CC0-1.0"}, a1, {**repaired("X1"), "license": "CC0-1.0"}])

        write({**repaired("A1"), "license": "CC0-1.0"})
        self.assertEqual(self.errors(), [])
        for name, a1, fragment in (
            ("another licence than the table's", {**repaired("A1"), "license": "CC-BY-NC-ND-4.0"},
             "the replacement of 'A1' changes license from 'EBI GWAS Catalog terms of use' to 'CC-BY-NC-ND-4.0'"),
            ("a licence change alone", {**row("A1"), "license": "CC0-1.0"},
             "the replacement of 'A1' changes none of its build inputs"),
        ):
            with self.subTest(name):
                write(a1)
                self.assert_refused(fragment)
        # From a value the table no longer gives, or ever gave, it is refused ...
        held = (self.root / "analyses.tsv").read_text()
        (self.root / "analyses.tsv").write_text(held.replace(BLANKET_LICENCE, "EMBL-EBI-Terms-of-Use", 1))
        write({**repaired("A1"), "license": "CC0-1.0"})
        self.assert_refused("the replacement of 'A1' changes license from 'EMBL-EBI-Terms-of-Use' to 'CC0-1.0'")
        # ... and from an earlier committed value of the same table, allowed.
        git = ["git", "-C", str(self.registry.parent), "-c", "user.name=f", "-c", "user.email=f@example.org"]
        subprocess.run([*git, "init", "-q"], check=True)
        self.licence_tables({"A1": "EMBL-EBI-Terms-of-Use", "A2": "CC0-1.0", "X1": "CC0-1.0", "N1": "CC0-1.0"})
        subprocess.run([*git, "add", "resources"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "the table as first read"], check=True)
        self.licence_tables({"A1": "CC0-1.0", "A2": "CC0-1.0", "X1": "CC0-1.0", "N1": "CC0-1.0"})
        self.assertEqual(self.errors(), [])

    def test_emit_stages_a_replacement_that_corrects_its_licence_from_the_registrys_tables(self) -> None:
        """Through `emit --increment`, whose staged bundle sits under `stores/.staging/`: the tables are the
        registry's, not the staging folder's (#647, the rehearsal of 28 December 2026)."""
        columns = (*COLUMNS, "license")
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, columns=columns, rows=[
            {**row("A1"), "license": BLANKET_LICENCE}, {**row("A2"), "license": BLANKET_LICENCE}])
        tables = self.licence_tables({"A1": "CC0-1.0", "A2": "CC0-1.0", "N1": "CC0-1.0"})
        rendered = Path(self._tmp.name) / "rendered"
        write_texts(rendered, table_texts(
            [{**row("N1"), "license": "CC0-1.0"}, {**repaired("A1"), "license": "CC0-1.0"}], columns=columns))
        (rendered / "increment.yaml").write_text(yaml.safe_dump({
            "reason": "fixture", "replacements": [{**FAULT, "analysis_ids": ["A1"]}], "erratum": ERRATUM,
            "source_snapshot": {"inventory_snapshot_id": "fixture-snapshot-v2"},
        }))
        selection = write_selection(Path(self._tmp.name) / "selection.tsv", ["N1", "A1"])

        def emit() -> tuple[int, str]:
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = emitter.main([STORE_ID, "--increment", "--from", str(rendered), "--command", "render fixture",
                                     "--selection", str(selection), "--registry-root", str(self.registry)])
            return code, err.getvalue()

        code, said = emit()
        self.assertEqual(code, 0, said)
        self.assertTrue((self.root / "increments" / "0001" / "analyses.tsv").is_file())
        self.assertEqual(self.errors(), [])
        # A licence directory that is missing or holds no study is an error naming it, never "no licence".
        shutil.rmtree(self.root / "increments")
        for name, damage, fragment in (
            ("an empty study table", lambda: tables.write_text(tables.read_text().splitlines()[0] + "\n"),
             f"{tables}: it lists no study"),
            ("no licence tables", lambda: shutil.rmtree(tables.parent), f"{tables.parent}: there are no licence tables"),
        ):
            with self.subTest(name):
                damage()
                code, said = emit()
                self.assertNotEqual(code, 0)
                self.assertIn(fragment, said)
                self.assertFalse((self.root / "increments").exists())

    def test_a_withdrawn_mixed_increment_leaves_its_retry_free_to_publish(self) -> None:
        first = write_mixed_increment(self.root)
        accept(first)
        edit_increment(first, status="withdrawn")
        retry = write_mixed_increment(self.root, number=2)
        accept(retry)
        self.assertEqual(self.errors(), [])
        publish(self.root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])
        # The withdrawn history keeps its structural checks.
        edit_increment(first, replacements=[{"issue": "#643", "analysis_ids": ["A1"]}])
        self.assert_refused("increment 0001: each replacement needs `fault`")

    def test_a_declaration_with_no_rows_names_each_missing_id(self) -> None:
        for name, rows in (("no analyses.tsv", []), ("a header only", None)):
            with self.subTest(name):
                shutil.rmtree(self.root / "increments", ignore_errors=True)
                directory = write_mixed_increment(self.root, rows=[], superseded=False)
                if rows is None:
                    write_texts(directory, table_texts([]))
                accept(directory)
                self.assert_refused("increment 0001: declares 'A1' but carries no row for it")
                self.assert_refused("increment 0001: declares 'X1' but carries no row for it")

    def test_a_removal_release_yaml_records_never_comes_back_without_evidence_it_was_never_admitted(self) -> None:
        # A removal made before Increments existed is recorded only in release.yaml (OGS-00033's GCST90278111).
        release = yaml.safe_load((self.root / "release.yaml").read_text())
        release["notes"] = "2026-11-26: X1 excluded and the release rebuilt from source with force (#532)."
        (self.root / "release.yaml").write_text(yaml.safe_dump(release))
        write_mixed_increment(self.root)
        self.assert_refused("increment 0001: re-admits 'X1', which release.yaml names; a removal made before "
                            "increments existed is recorded only there")
        shutil.rmtree(self.root / "increments")
        write_mixed_increment(self.root, readmissions=[
            {**CHANGE, "never_admitted": "release.yaml names X1 as refused at resolution, never published",
             "analysis_ids": ["X1"]}])
        self.assertEqual(self.errors(), [])

    def test_a_dropped_analysis_never_comes_back_by_re_admission(self) -> None:
        accept(write_increment(self.root, rows=[], drops=[{"analysis_id": "A3", "reason": "z", "defect": True}],
                               erratum=ERRATUM))
        publish(self.root, 1, self.artifacts)
        directory = write_increment(self.root, 2, rows=[repaired("A3")],
                                    readmissions=[{**CHANGE, "analysis_ids": ["A3"]}])
        self.assert_refused("'A3' was dropped by increment 0001; a dropped Analysis never comes back")
        del directory

    def test_a_correction_beside_them_is_refused_as_now(self) -> None:
        write_mixed_increment(self.root, corrections=[
            {"analysis_id": "A3", "outcome": "imputation_corrected", "reason": "x"}])
        self.assert_refused("declares a correction")


class TestTheFoldOfReplacementsAndReadmissions(IncrementTestCase):
    """The fold puts each replaced or re-admitted Analysis's new row in its old one's place (ADR 0046 §11)."""

    def setUp(self) -> None:
        super().setUp()
        self.root = write_hybrid_bundle(self.registry, rows=[
            row("A1"), row("A2"), row("A3"), row("X1", excluded="no_build_eligible_rows"),
            row("X2", excluded="ancestry_unassigned"),
        ])

    def test_a_correction_rehearses_after_a_published_replacement_of_an_added_analysis(self) -> None:
        from ogstores import correction

        accept(write_increment(self.root, rows=[row("N1")]))
        publish(self.root, 1, self.artifacts)
        # 0002 replaces N1 with a new Quality Check measurement: its evidence supersedes 0001's.
        second = write_increment(self.root, 2, rows=[repaired("N1")], qc_result="not_applicable",
                                 replacements=[{**FAULT, "analysis_ids": ["N1"]}], erratum=ERRATUM)
        b = self.load()
        write_texts(second, increment.superseded(b, increment.get(b, 2)))
        accept(second)
        publish(self.root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])
        write_increment(self.root, 3, rows=[row("A3")], qc_result="unmeasured", ancestry="EUR unmeasured",
                        corrections=[{"analysis_id": "A3", "outcome": "imputation_corrected", "reason": "A3: fix"}])

        folded = correction.rehearse(self.load(), 3)

        self.assertIn("A3", folded["analyses.tsv"])

    def test_one_row_per_id_in_the_spliced_order_and_the_old_rows_kept(self) -> None:
        directory = write_mixed_increment(self.root)
        accept(directory)

        texts = increment.fold(self.load(), 1)

        folded = [dict(zip(COLUMNS, line.split("\t"))) for line in texts["analyses.tsv"].splitlines()[1:]]
        # Kept rows keep their order; the increment's follow in its own order (ADR 0112 §2).
        self.assertEqual([(r["analysis_index"], r["analysis_id"]) for r in folded],
                         [("0", "A2"), ("1", "A3"), ("2", "X2"), ("3", "N1"), ("4", "A1"), ("5", "X1")])
        by_id = {r["analysis_id"]: r for r in folded}
        self.assertEqual(by_id["A1"]["source_file"], "/data/repaired/A1.tsv")
        self.assertEqual((by_id["X1"]["exclude_from_build"], by_id["X1"]["inclusion_reason"]), ("", ""))
        self.assertEqual(by_id["A2"]["inclusion_reason"],
                         "excluded: removed_in_increment_0001: P is a joint test (joint_2df), not the 1-df Wald test")
        qc = [line.split("\t") for line in texts["sidecars/quality_checks.tsv"].splitlines()[1:]]
        self.assertEqual([(r[0], r[1]) for r in qc],
                         [("A2", "true"), ("A3", ""), ("X2", "true"), ("N1", ""), ("A1", ""), ("X1", "")])
        # X1's exclusion reason is replaced, never left beside its admitted row.
        exclusions = [line.split("\t")[0] for line in texts["sidecars/exclusions.tsv"].splitlines()[1:]]
        self.assertEqual(exclusions, ["X2", "A2"])
        ancestry = [line.split("\t")[0] for line in texts["sidecars/ancestry.tsv"].splitlines()[1:]]
        self.assertEqual(ancestry, ["A2", "A3", "X2", "N1", "A1", "X1"])

        publish(self.root, 1, self.artifacts)
        self.assertEqual(self.errors(), [])
        kept = read_rows(directory / "superseded" / "analyses.tsv")
        self.assertEqual([(r["analysis_id"], r["source_file"], r["exclude_from_build"]) for r in kept],
                         [("A1", "/data/source/A1.tsv", ""), ("X1", "/data/source/X1.tsv", "true")])
        derived = paths.build_manifest_path(STORE_ID, root=self.artifacts).read_text().splitlines()
        self.assertEqual([line.split("\t")[:2] for line in derived[1:]],
                         [["0", "A3"], ["1", "N1"], ["2", "A1"], ["3", "X1"]])

    def test_a_published_replacement_is_checked_as_folded(self) -> None:
        accept(write_mixed_increment(self.root))
        publish(self.root, 1, self.artifacts)
        text = (self.root / "analyses.tsv").read_text()
        (self.root / "analyses.tsv").write_text(text.replace("/data/repaired/A1.tsv", "/data/source/A1.tsv"))
        self.assert_refused("increment 0001 row 'A1' is not folded")

    def test_a_later_increment_may_replace_an_earlier_addition(self) -> None:
        accept(write_increment(self.root, rows=[row("N5")]))
        publish(self.root, 1, self.artifacts)
        directory = write_increment(self.root, 2, rows=[repaired("N5")], erratum=ERRATUM,
                                    replacements=[{**FAULT, "analysis_ids": ["N5"]}])
        b = self.load()
        write_texts(directory, increment.superseded(b, increment.get(b, 2)))
        accept(directory)
        self.assertEqual(self.errors(), [])
        publish(self.root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])
        self.assertEqual([r["source_file"] for r in read_rows(self.root / "analyses.tsv") if r["analysis_id"] == "N5"],
                         ["/data/repaired/N5.tsv"])

    def test_the_not_imputed_table_stays_right(self) -> None:
        # A1 is replaced and stays built, so its entry stands; X1 was never built, so it has none.
        table = carry_not_imputed(self.root, {"A1": "sparse source", "A3": "sparse source"})
        recipe = (self.root / "build.yaml").read_bytes()
        accept(write_mixed_increment(self.root, drops=[]))
        b = self.load()
        texts = increment.fold(b, 1)
        self.assertNotIn(bundle.NOT_IMPUTED_SIDECAR, texts)
        self.assertNotIn("build.yaml", texts)
        self.assertIsNone(increment.not_imputed_change(b, 1))
        publish(self.root, 1, self.artifacts)
        self.assertEqual((self.root / bundle.NOT_IMPUTED_SIDECAR).read_bytes(), table)
        self.assertEqual((self.root / "build.yaml").read_bytes(), recipe)
        self.assertEqual(self.errors(), [])


class TestTheRouteChecksReplacementsApartFromDrops(IncrementTestCase):
    """`increment_changes` holds a splice's report to the declaration, a replacement never read as a drop (#643)."""

    def test_the_report_names_replacements_apart_from_drops_and_adds(self) -> None:
        root = write_hybrid_bundle(self.registry, rows=[
            row("A1"), row("A2"), row("A3"), row("X1", excluded="no_build_eligible_rows"),
            row("X2", excluded="ancestry_unassigned"),
        ])
        materialise_work(root, self.artifacts)
        accept(write_mixed_increment(root))
        self.assertEqual(amendment.increment_changes(self.load(), 1, self.artifacts), [])
        # The engine's report: a replaced id is both added and dropped, and listed as replaced (ADR 0112 §1).
        report = {"added": ["N1", "A1", "X1"], "replaced": ["A1"], "dropped": ["A2", "A1"], "n_analyses_after": 4,
                  "analysis_map": {"A1": None, "A2": None, "A3": 0}}
        self.assertEqual(amendment.increment_changes(self.load(), 1, self.artifacts, splice_report=report), [])
        for wrong, fragment in (
            ({**report, "dropped": ["A2"]}, "the splice dropped ['A2'], not the declared drops ['A2'] and replacements ['A1']"),
            ({**report, "replaced": []}, "the splice replaced [], not the declared ['A1']"),
            ({k: v for k, v in report.items() if k != "replaced"}, "must list `replaced`"),
            ({**report, "added": ["N1", "A1"]}, "added"),
            ({**report, "n_analyses_after": 5}, "n_analyses_after"),
            # The old A1 kept at index 0 beside the new one: the replaced id would be in the Store twice.
            ({**report, "analysis_map": {"A1": 0, "A2": None, "A3": 1}},
             "kept the published 'A1' beside its replacement"),
        ):
            with self.subTest(fragment=fragment):
                changes = amendment.increment_changes(self.load(), 1, self.artifacts, splice_report=wrong)
                self.assertTrue(any(fragment in c for c in changes), changes)

    def test_eaf_source_first_use_leaves_every_kept_analysis_as_published(self) -> None:
        """The published manifest predates `eaf_source`; the folded one has it, blank for each kept row."""
        root = write_hybrid_bundle(self.registry, rows=[
            row("A1"), row("A2"), row("A3"), row("X1", excluded="no_build_eligible_rows"),
            row("X2", excluded="ancestry_unassigned"),
        ])
        materialise_work(root, self.artifacts)
        accept(write_mixed_increment(root, columns=(*COLUMNS, "eaf_source"), rows=[
            row("N1"), repaired("A1"), {**repaired("X1"), "eaf_source": "reference_panel"}]))
        self.assertEqual(amendment.increment_changes(self.load(), 1, self.artifacts), [])

    def test_a_bundle_that_has_excluded_nothing_takes_its_first_add_and_its_first_drop(self) -> None:
        """The MVP Stores' `analyses.tsv` has no exclusion columns: an add folds without them, a drop brings them."""
        columns = tuple(c for c in COLUMNS if c not in increment.EXCLUSION_COLUMNS)
        root = write_hybrid_bundle(self.registry, rows=[row("A1"), row("A2")], columns=columns)
        shutil.rmtree(root / "sidecars")
        materialise_work(root, self.artifacts)
        for name in ("build", "complete"):
            planned = next(s for s in plan.plan(self.load(), self.artifacts) if s.name == name)
            path = paths.record_path(STORE_ID, name, root=self.artifacts)
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({"step": name, "success": True, "planned_argv": planned.argv}))
        path.with_name("completion-register.json").write_text(json.dumps({
            "step": "completion-register", "success": True, "inputs": [str(path)]}))

        def step(number: int, **change: Any) -> list[dict[str, str]]:
            directory = write_increment(root, number, columns=columns, **change)
            shutil.rmtree(directory / "sidecars", ignore_errors=True)
            accept(directory)
            self.assertEqual(amendment.increment_changes(self.load(), number, self.artifacts), [])
            publish(root, number, self.artifacts)
            self.assertEqual(self.errors(), [])
            self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])
            return read_rows(root / "analyses.tsv")

        self.assertEqual(tuple(step(1, rows=[row("N1")])[0]), columns)
        rows = step(2, rows=[row("N2")], drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}])
        self.assertEqual(tuple(rows[0]), (*columns, *increment.EXCLUSION_COLUMNS))
        self.assertEqual({r["analysis_id"]: (r["exclude_from_build"], r["inclusion_reason"]) for r in rows}, {
            "A1": ("", ""), "A2": ("true", "excluded: removed_in_increment_0002: fixture"), "N1": ("", ""), "N2": ("", ""),
        })

    def test_an_ordinary_report_without_replaced_is_read_as_before(self) -> None:
        root = write_hybrid_bundle(self.registry)
        materialise_work(root, self.artifacts)
        accept(write_increment(root, drops=[{"analysis_id": "A2", "reason": "fixture", "defect": False}]))
        report = {"added": ["N1"], "dropped": ["A2"], "n_analyses_after": 2}
        self.assertEqual(amendment.increment_changes(self.load(), 1, self.artifacts, splice_report=report), [])
        changes = amendment.increment_changes(self.load(), 1, self.artifacts,
                                              splice_report={**report, "replaced": ["A1"]})
        self.assertTrue(any("the splice replaced ['A1'], not the declared []" in c for c in changes), changes)


def write_declarations(path: Path, header: tuple[str, ...], rows: list[tuple[str, ...]]) -> Path:
    path.write_text("\n".join(["\t".join(header), *("\t".join(r) for r in rows)]) + "\n", encoding="utf-8")
    return path


class TestCandidateGenerationCarriesReplacementsAndReadmissions(IncrementTestCase):
    """The roster and the emit take replacements and re-admissions to a candidate increment (#643)."""

    def setUp(self) -> None:
        super().setUp()
        self.root = write_hybrid_bundle(self.registry, rows=[
            row("A1"), row("A2"), row("A3"), row("X1", excluded="no_build_eligible_rows"),
            row("X2", excluded="ancestry_unassigned"),
        ])

    def test_only_what_a_built_release_and_its_published_increments_hold_is_published(self) -> None:
        """The scale gate exempts a row still on the file and scale a Store published (ADR 0046 §9). A
        Candidate Bundle, or an accepted one not yet built, has published nothing, and an open
        Increment's rows are not published either: neither may exempt its own rows (#643 F2 review).
        An excluded audit row is not held by the Store, so a re-admission of it is judged like a new
        Analysis (#647 review: OGS-00011's 1,645 excluded rows skipped the n check)."""
        self.assertEqual(sorted(generate_candidate.published_sources(STORE_ID, self.registry)),
                         ["A1", "A2", "A3"])
        added = write_increment(self.root, 1, rows=[row("N1"), row("N2", excluded="ancestry_unassigned")])
        for status in ("candidate", "accepted"):
            edit_increment(added, status=status)
            self.assertNotIn("N1", generate_candidate.published_sources(STORE_ID, self.registry))
        edit_increment(added, status="published")
        self.assertIn("N1", generate_candidate.published_sources(STORE_ID, self.registry))
        self.assertNotIn("N2", generate_candidate.published_sources(STORE_ID, self.registry))
        release = self.root / "release.yaml"
        for status in ("candidate", "accepted", "withdrawn"):
            document = yaml.safe_load(release.read_text(encoding="utf-8"))
            release.write_text(yaml.safe_dump({**document, "status": status}), encoding="utf-8")
            self.assertEqual(generate_candidate.published_sources(STORE_ID, self.registry), {}, status)

    def test_one_entry_per_fault_read_from_a_table_of_ids(self) -> None:
        table = write_declarations(Path(self._tmp.name) / "replacements.tsv",
                                   ("analysis_id", "fault", "issue", "repaired"), [
            ("A1", "SE rounded", "#643", "checksum"), ("A2", "per SD of genotype", "#643", "original_sd"),
            ("A3", "SE rounded", "#643", "checksum"),
        ])
        self.assertEqual(emitter.read_declarations(table, increment.REPLACEMENTS_KEY), (
            {"fault": "SE rounded", "issue": "#643", "repaired": ["checksum"], "analysis_ids": ["A1", "A3"]},
            {"fault": "per SD of genotype", "issue": "#643", "repaired": ["original_sd"], "analysis_ids": ["A2"]},
        ))
        counted = write_declarations(Path(self._tmp.name) / "counted.tsv",
                                     ("analysis_id", "fault", "issue", "repaired", "filter_evidence"),
                                     [("A1", "linear 0/1", "#643", "stored_effect_scale, n_cases", ""),
                                      ("A2", "linear 0/1", "#643", "stored_effect_scale,n_cases", ""),
                                      ("A3", "linear 0/1", "#643", "checksum", "the source now has INFO")])
        self.assertEqual(emitter.read_declarations(counted, increment.REPLACEMENTS_KEY), (
            {"fault": "linear 0/1", "issue": "#643", "repaired": ["stored_effect_scale", "n_cases"],
             "analysis_ids": ["A1", "A2"]},
            {"fault": "linear 0/1", "issue": "#643", "repaired": ["checksum"],
             "filter_evidence": "the source now has INFO", "analysis_ids": ["A3"]},
        ))
        floors = write_declarations(Path(self._tmp.name) / "floors.tsv",
                                    ("analysis_id", "fault", "issue", "repaired", "filter_evidence", "maf_threshold"),
                                    [("A1", "SE from P withdrawn", "#643", "", "1% floor", "0.01"),
                                     ("A2", "SE from P withdrawn", "#643", "", "1% floor", "0.01")])
        self.assertEqual(emitter.read_declarations(floors, increment.REPLACEMENTS_KEY), (
            {"fault": "SE from P withdrawn", "issue": "#643", "repaired": [], "filter_evidence": "1% floor",
             "moved_filters": {"maf_threshold": "0.01"}, "analysis_ids": ["A1", "A2"]},
        ))
        for rows, header, fragment in (
            ([("A1", "", "#643", "checksum")], ("analysis_id", "fault", "issue", "repaired"), "blank fault"),
            ([("A1", "x", "#643", "")], ("analysis_id", "fault", "issue", "repaired"), "blank repaired"),
            ([("A1", "x", "#643", "checksum"), ("A1", "y", "#643", "checksum")],
             ("analysis_id", "fault", "issue", "repaired"), "lists ['A1'] twice"),
            ([("A1", "x", "checksum")], ("analysis_id", "fault", "repaired"), "names no issue column"),
            ([("A1", "x", "#643")], ("analysis_id", "fault", "issue"), "names no repaired column"),
        ):
            with self.subTest(fragment=fragment):
                bad = write_declarations(Path(self._tmp.name) / "bad.tsv", header, rows)
                with self.assertRaises(emitter.EmitError) as raised:
                    emitter.read_declarations(bad, increment.REPLACEMENTS_KEY)
                self.assertIn(fragment, str(raised.exception))

    def candidate(self, **changes: Any) -> emitter.IncrementCandidate:
        # X1 is re-admitted from the same file, so its checksum is its own bundle row's.
        texts = table_texts([row("N1"), repaired("A1"), row("X1")])
        fields: dict[str, Any] = {
            "analyses_tsv": texts["analyses.tsv"],
            "sidecars": {k.removeprefix("sidecars/"): v for k, v in texts.items() if k.startswith("sidecars/")},
            "selection": ("N1", "A1", "X1"), "require_added": ("N1",),
            "replacements": ({**FAULT, "analysis_ids": ["A1"]},),
            "readmissions": ({**CHANGE, "analysis_ids": ["X1"]},),
            "erratum": ERRATUM,
        }
        fields.update(changes)
        return increment_candidate(**fields)

    def test_the_emit_writes_the_declarations_and_the_superseded_rows(self) -> None:
        emitted = emitter.emit_increment(self.candidate(), self.registry)
        document = yaml.safe_load((emitted / "increment.yaml").read_text())
        self.assertEqual(document["replacements"], [{**FAULT, "analysis_ids": ["A1"]}])
        self.assertEqual(document["readmissions"], [{**CHANGE, "analysis_ids": ["X1"]}])
        self.assertEqual([r["analysis_id"] for r in read_rows(emitted / "superseded" / "analyses.tsv")], ["A1", "X1"])
        self.assertEqual(self.errors(), [])

    def test_the_emit_refuses_a_declared_id_off_the_roster_and_another_ids_checksum(self) -> None:
        cases = (
            (self.candidate(selection=("N1", "A1")), "increment rows ['X1'] are not listed in the selection"),
            (self.candidate(analyses_tsv=self.candidate().analyses_tsv.replace(
                row("N1")["checksum"], row("A3")["checksum"])), "the checksum of bundle row 'A3'"),
        )
        for candidate, fragment in cases:
            with self.subTest(fragment=fragment):
                with self.assertRaises(emitter.EmitError) as raised:
                    emitter.emit_increment(candidate, self.registry)
                self.assertIn(fragment, str(raised.exception))
                self.assertFalse((self.root / "increments").exists())

    def test_the_roster_takes_a_held_id_only_when_it_is_declared(self) -> None:
        from types import SimpleNamespace

        tmp = Path(self._tmp.name)
        selection = write_selection(tmp / "selection.tsv", ["N1", "A1", "X1"])
        replacements = write_declarations(tmp / "r.tsv", ("analysis_id", "fault", "issue", "repaired"),
                                          [("A1", "f", "#643", "checksum")])
        readmissions = write_declarations(tmp / "x.tsv", ("analysis_id", "changed", "evidence"), [("X1", "c", "#640")])
        inventory = [SimpleNamespace(analysis_id=a, ready=True) for a in ("N1", "A1", "X1", "A2")]

        def select(replace: Path | None, readmit: Path | None, listed: Path = selection) -> list[str]:
            pipeline = SimpleNamespace(store_id=STORE_ID, registry_root=self.registry, args=SimpleNamespace(
                selection=str(listed), replacements=replace and str(replace), readmissions=readmit and str(readmit)))
            return [r.analysis_id for r in generate_candidate.increment_selection(pipeline, inventory, inventory)]

        with self.assertRaises(generate_candidate.CandidateError) as raised:
            select(None, None)
        self.assertIn("already in the bundle or an increment: ['A1', 'X1']", str(raised.exception))
        self.assertEqual(select(replacements, readmissions), ["N1", "A1", "X1"])
        with self.assertRaises(generate_candidate.CandidateError) as raised:
            select(replacements, readmissions, write_selection(tmp / "short.tsv", ["N1", "A1"]))
        self.assertIn("declared but not in the selection: ['X1']", str(raised.exception))


#: A repaired copy's record, as Manifest Generation writes it beside the rows (ADR 0046 §9).
SOURCE_REPAIRS_HEADER = "analysis_id\trepair\tfault\toriginal_sha256\tsha256\tparameters\n"


def source_repairs(*analysis_ids: str, repair: str = "linear_0_1", seed: str = "repaired",
                   parameters: str = '{"case_fraction":0.25}') -> str:
    """``sidecars/source_repairs.tsv`` for `analysis_ids`, each read from its `repaired` copy."""
    return SOURCE_REPAIRS_HEADER + "".join(
        f"{a}\t{repair}\tlinear_0_1\t{row(a)['checksum']}\t{row(a, seed=seed)['checksum']}\t{parameters}\n"
        for a in analysis_ids)


class TestSourceRepairsThroughAnIncrement(IncrementTestCase):
    """A replacement from a repaired copy carries its `source_repairs.tsv` row into the bundle (#643).

    The bundle's record of the repaired copies its rows read is what lets a forced rebuild of a release
    `rescale-effects` corrected by `linear_0_1` go ahead (`amendment.unapplied_corrections`), so a repair
    published through an Increment must leave it there, as a fresh generation would.
    """

    #: A linear_0_1 row carries the counts its copy's case fraction (0.25) came from.
    COLUMNS = (*COLUMNS, "n_cases", "n_controls")
    COUNTS = {"n_cases": "250", "n_controls": "750", "sample_size_kind": "case_control"}

    def setUp(self) -> None:
        super().setUp()
        self.root = write_hybrid_bundle(self.registry, rows=[{**row(a), **self.COUNTS} for a in ("A1", "A2", "A3")],
                                        columns=self.COLUMNS)

    def repair(self, number: int, analysis_id: str, sidecar: str | None = None) -> Path:
        directory = write_increment(self.root, number, rows=[repaired(analysis_id, **self.COUNTS)], erratum=ERRATUM,
                                    replacements=[{**FAULT, "analysis_ids": [analysis_id]}], columns=self.COLUMNS)
        (directory / "sidecars" / "source_repairs.tsv").write_text(
            sidecar if sidecar is not None else source_repairs(analysis_id), encoding="utf-8")
        b = self.load()
        write_texts(directory, increment.superseded(b, increment.get(b, number)))
        return directory

    def rescaled(self, analysis_id: str, after: str = "release-1") -> list[str]:
        """The forced-rebuild refusal, with `analysis_id` recorded as rescaled by linear_0_1 on release `after`.

        The correction is placed in publication order by the release it rescaled, as the fold places it.
        """
        held = next(r for r in read_rows(self.root / "analyses.tsv") if r["analysis_id"] == analysis_id)
        before = (self.root / "validation.yaml").read_text(encoding="utf-8")
        record = yaml.safe_load(before)
        record["effect_scale_corrections"] = [{"release_id": "R1", "replaced_release_id": after,
                                               "table": {"path": "t.tsv"}, "rescaled": [
            {"analysis_id": analysis_id, "basis": "linear_0_1", "factor": 4.279,
             "to": {k: held[k] for k in ("stored_effect_scale", "original_effect_scale", "sample_size_kind")}}]}]
        (self.root / "validation.yaml").write_text(yaml.safe_dump(record), encoding="utf-8")
        try:
            return amendment.unapplied_corrections(self.load())
        finally:  # the history is the question's, not the bundle's
            (self.root / "validation.yaml").write_text(before, encoding="utf-8")

    def test_a_repair_replacement_creates_the_sidecar_and_leaves_the_bundle_rebuildable(self) -> None:
        self.assertIn("names no linear_0_1 copy", " ".join(self.rescaled("A1")))
        directory = self.repair(1, "A1")
        self.assertEqual(self.errors(), [])
        accept(directory)
        publish(self.root, 1, self.artifacts)
        self.assertEqual(self.errors(), [])
        self.assertEqual((self.root / "sidecars" / "source_repairs.tsv").read_text(), source_repairs("A1"))
        self.assertEqual(self.rescaled("A1"), [])

    def test_a_later_repair_adds_its_row_and_a_second_repair_of_one_analysis_takes_its_place(self) -> None:
        accept(self.repair(1, "A1"))
        publish(self.root, 1, self.artifacts)
        accept(self.repair(2, "A3"))
        publish(self.root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])
        self.assertEqual((self.root / "sidecars" / "source_repairs.tsv").read_text(),
                         source_repairs("A1") + source_repairs("A3").removeprefix(SOURCE_REPAIRS_HEADER))
        directory = write_increment(self.root, 3, rows=[repaired("A1", checksum=row("A1", seed="again")["checksum"], **self.COUNTS)],
                                    erratum=ERRATUM, replacements=[{**FAULT, "analysis_ids": ["A1"]}], columns=self.COLUMNS)
        again = source_repairs("A1", seed="again").replace(row("A1")["checksum"], row("A1", seed="repaired")["checksum"])
        (directory / "sidecars" / "source_repairs.tsv").write_text(again, encoding="utf-8")
        b = self.load()
        write_texts(directory, increment.superseded(b, increment.get(b, 3)))
        accept(directory)
        publish(self.root, 3, self.artifacts)
        self.assertEqual(self.errors(), [])
        held = read_rows(self.root / "sidecars" / "source_repairs.tsv")
        self.assertEqual([(r["analysis_id"], r["sha256"]) for r in held],
                         [("A3", row("A3", seed="repaired")["checksum"]), ("A1", row("A1", seed="again")["checksum"])])

    def test_a_replacement_from_an_unrepaired_source_takes_its_row_out_of_the_record(self) -> None:
        accept(self.repair(1, "A1"))
        accept_and_publish = (lambda n: (accept(self.root / "increments" / f"{n:04d}"), publish(self.root, n, self.artifacts)))
        publish(self.root, 1, self.artifacts)
        accept(self.repair(2, "A3"))
        publish(self.root, 2, self.artifacts)
        directory = write_increment(self.root, 3, rows=[repaired("A1", checksum=row("A1", seed="upstream")["checksum"], **self.COUNTS)],
                                    erratum=ERRATUM, replacements=[{**FAULT, "analysis_ids": ["A1"]}], columns=self.COLUMNS)
        b = self.load()
        write_texts(directory, increment.superseded(b, increment.get(b, 3)))
        accept_and_publish(3)
        self.assertEqual(self.errors(), [])
        self.assertEqual([r["analysis_id"] for r in read_rows(self.root / "sidecars" / "source_repairs.tsv")], ["A3"])

    def test_a_record_with_another_header_or_for_other_bytes_is_refused(self) -> None:
        cases = (
            ("analysis_id\trepair\tsha256\nA1\tlinear_0_1\tx\n", "source_repairs.tsv"),
            (source_repairs("A1", seed="other"), "not its row's checksum"),
            (source_repairs("A1") + source_repairs("Z9").removeprefix(SOURCE_REPAIRS_HEADER), "'Z9'"),
            (source_repairs("A1", parameters=""), "records no parameters"),
            (source_repairs("A1", parameters='{"k":1}'), "name ['k']"),
        )
        for text, fragment in cases:
            with self.subTest(fragment=fragment):
                shutil.rmtree(self.root / "increments", ignore_errors=True)
                self.repair(1, "A1", text)
                self.assert_refused(fragment)

    def test_a_z_to_beta_replacements_erratum_says_its_sd_was_estimated_from_z_scores(self) -> None:
        # The Catalog says it on the row; the Release Erratum that lists the replacement says it too (#643).
        record = source_repairs("A1", repair="z_to_beta", parameters="").replace("\tlinear_0_1\t", "\teffect_is_a_z_score\t")
        self.repair(1, "A1", record)
        self.assert_refused("the erratum does not say the z_to_beta Analyses ['A1'] are now "
                            "'per SD, estimated from Z-scores'")
        shutil.rmtree(self.root / "increments")
        directory = self.repair(1, "A1", record)
        declaration = yaml.safe_load((directory / increment.INCREMENT_FILE).read_text(encoding="utf-8"))
        declaration["erratum"] = {**ERRATUM, "text": "A1 held a Z-score; it is now per SD, estimated from Z-scores."}
        (directory / increment.INCREMENT_FILE).write_text(yaml.safe_dump(declaration), encoding="utf-8")
        self.assertEqual(self.errors(), [])

    def test_the_bundles_own_record_is_checked_against_its_rows(self) -> None:
        (self.root / "sidecars" / "source_repairs.tsv").write_text(source_repairs("A2"), encoding="utf-8")
        self.assert_refused("sidecars/source_repairs.tsv: 'A2'")
        (self.root / "sidecars" / "source_repairs.tsv").write_text(
            source_repairs("A2", seed="a"), encoding="utf-8")
        self.assertEqual(self.errors(), [])

    def test_the_emit_carries_the_record_into_a_bundle_that_has_none(self) -> None:
        texts = table_texts([repaired("A1", **self.COUNTS)], columns=self.COLUMNS)
        sidecars = {k.removeprefix("sidecars/"): v for k, v in texts.items() if k.startswith("sidecars/")}
        candidate = increment_candidate(
            analyses_tsv=texts["analyses.tsv"], sidecars={**sidecars, "source_repairs.tsv": source_repairs("A1")},
            selection=("A1",), require_added=(), replacements=({**FAULT, "analysis_ids": ["A1"]},), erratum=ERRATUM)
        emitted = emitter.emit_increment(candidate, self.registry)
        self.assertEqual((emitted / "sidecars" / "source_repairs.tsv").read_text(), source_repairs("A1"))
        self.assertEqual(self.errors(), [])


if __name__ == "__main__":
    unittest.main()
