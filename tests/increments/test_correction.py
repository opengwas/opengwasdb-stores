#!/usr/bin/env python3
"""A same-ID correction, rehearsed in memory only (ADR 0045's 17 December amendment, #626).

The first slice of #626: an Increment Bundle that explicitly declares
`corrections` is folded, in memory, through the one pure fold
(`ogstores.increment.fold`), by `ogstores.correction.rehearse`. Nothing is
written, and nothing publishes it: every ordinary entry point still refuses
a replace (ADR 0045 §2), and refuses any declared correction. Acceptance
binding to parent and intermediate fingerprints, the immutable originals,
the erratum and recovery belong to the publication stage (#627) and the
engine's proof (opengwas/opengwasdb#596).

Every fixture is synthetic, in a temporary directory.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from manifest_generation import check_bundles
from ogstores import amendment, bundle, correction, increment, manifest
from test_increments import (
    ANCESTRY_HEADER, COLUMNS, EXCLUSIONS_HEADER, QC_HEADER, accept, code_of, edit_increment, materialise_work,
    row, tsv, write_hybrid_bundle, write_texts,
)

STORE_ID = "OGS-00091"
#: The bundle's columns, with the reviewed sample-size-column exclusion (#618, opengwasdb ADR 0117).
CORRECTION_COLUMNS = (*COLUMNS, "sample_size_column_exclusion_reason")
STUDY_COUNT_REASON = "n column holds values up to 52 against a sample_size of 1000, a count of studies"


def texts(rows: list[dict[str, str]], *, qc_result: str = "passed", columns: tuple[str, ...] = CORRECTION_COLUMNS,
          numbered: bool = True) -> dict[str, str]:
    """analyses.tsv and its three sidecars for `rows`; `qc_result` tells one version's evidence from another's."""
    if numbered:
        rows = [{**r, "analysis_index": str(i)} for i, r in enumerate(rows)]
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
    ancestry = [{"analysis_id": r["analysis_id"], "assigned_ancestry": f"EUR {qc_result}"} for r in rows]
    return {
        "analyses.tsv": tsv(columns, rows),
        "sidecars/quality_checks.tsv": tsv(QC_HEADER, qc),
        "sidecars/exclusions.tsv": tsv(EXCLUSIONS_HEADER, exclusions),
        "sidecars/ancestry.tsv": tsv(ANCESTRY_HEADER, ancestry),
    }


BASE_ROWS = [row("A1"), row("A2"), row("X1", excluded="no_build_eligible_rows"), row("A3")]


def write_bundle(registry: Path, rows: list[dict[str, str]] | None = None) -> Path:
    """A validated Reference-Completed Hybrid: A1, A2, excluded X1, A3."""
    root = write_hybrid_bundle(registry)
    for path in (root / "sidecars").iterdir():
        path.unlink()
    write_texts(root, texts(rows if rows is not None else BASE_ROWS))
    return root


def write_correction(bundle_root: Path, number: int = 1, *, rows: list[dict[str, str]],
                     corrections: list[dict[str, Any]] | None, columns: tuple[str, ...] = CORRECTION_COLUMNS,
                     evidence: str = "unmeasured", **declaration: Any) -> Path:
    """An Increment Bundle carrying `rows` (with corrected `evidence`) and declaring `corrections`."""
    directory = bundle_root / increment.INCREMENTS_DIRNAME / f"{number:04d}"
    directory.mkdir(parents=True)
    write_texts(directory, texts(rows, qc_result=evidence, columns=columns))
    document: dict[str, Any] = {
        "increment": number, "store_id": bundle_root.name, "status": "candidate",
        "reason": "fixture correction", "created_at": "2026-12-17T00:00:00Z",
        "generator": {"version": "sha256:" + "b" * 64, "commands": ["fixtures/generate.py --increment"]},
        "source_snapshot": {"inventory_snapshot_id": "fixture-snapshot-v2"},
        "require_added": [], "drops": [], "erratum": None,
        "acceptance": None, "accepted_warnings": [], "published": None,
    }
    if corrections is not None:
        document["corrections"] = corrections
    document.update(declaration)
    (directory / increment.INCREMENT_FILE).write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return directory


def imputation(analysis_id: str) -> dict[str, str]:
    return {"analysis_id": analysis_id, "outcome": "imputation_corrected", "reason": f"{analysis_id}: reviewed fix"}


def table(text: str) -> list[dict[str, str]]:
    lines = text.splitlines()
    header = lines[0].split("\t")
    return [dict(zip(header, line.split("\t"))) for line in lines[1:]]


def ids(text: str) -> list[str]:
    return [r["analysis_id"] for r in table(text)]


class CorrectionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.registry = Path(temporary.name) / "stores"
        self.registry.mkdir()
        self.root = write_bundle(self.registry)

    def load(self) -> bundle.Bundle:
        return bundle.load(STORE_ID, registry_root=self.registry)


class TestTheRehearsal(CorrectionTestCase):
    def test_a_replacement_swaps_the_one_active_row_and_its_sidecars_in_splice_order(self) -> None:
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

        folded = correction.rehearse(self.load(), 1)

        # Kept Analyses keep their relative order, and the replaced one follows them,
        # renumbered: ADR 0112 §2's analysis_map, a replace being a drop and an add.
        analyses = table(folded["analyses.tsv"])
        self.assertEqual([r["analysis_id"] for r in analyses], ["A2", "X1", "A3", "A1"])
        self.assertEqual([r["analysis_index"] for r in analyses], ["0", "1", "2", "3"])
        for name in ("sidecars/quality_checks.tsv", "sidecars/ancestry.tsv"):
            rows = table(folded[name])
            self.assertEqual([r["analysis_id"] for r in rows], ["A2", "X1", "A3", "A1"], name)
        qc = {r["analysis_id"]: r["eaf_orientation"] for r in table(folded["sidecars/quality_checks.tsv"])}
        self.assertEqual(qc, {"A1": "unmeasured", "A2": "passed", "X1": "passed", "A3": "passed"})
        ancestry = {r["analysis_id"]: r["assigned_ancestry"] for r in table(folded["sidecars/ancestry.tsv"])}
        self.assertEqual(ancestry["A1"], "EUR unmeasured")
        # No removal exclusion for an active replacement; the old exclusion stands.
        self.assertEqual(folded["sidecars/exclusions.tsv"], (self.root / "sidecars/exclusions.tsv").read_text())
        # Nothing is written.
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, before)


    def test_it_accepts_nothing_and_holds_an_accepted_correction_to_its_bytes(self) -> None:
        directory = write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        correction.rehearse(self.load(), 1)
        self.assertEqual(increment.get(self.load(), 1).status, "candidate")
        self.assertIsNone(increment.get(self.load(), 1).document["acceptance"])

        accept(directory)
        correction.rehearse(self.load(), 1)
        edit_increment(directory, corrections=[{**imputation("A1"), "reason": "another reason"}])
        with self.assertRaisesRegex(correction.CorrectionRefused, "changed after the owner accepted it"):
            correction.rehearse(self.load(), 1)

    def test_kept_rows_and_old_exclusions_are_unchanged_beside_an_add_and_a_drop(self) -> None:
        write_correction(self.root, rows=[row("N1"), row("A1")], corrections=[imputation("A1")],
                         drops=[{"analysis_id": "A3", "reason": "fixture", "defect": False}])
        folded = correction.rehearse(self.load(), 1)
        before = {r["analysis_id"]: r for r in table((self.root / "analyses.tsv").read_text())}
        after = {r["analysis_id"]: r for r in table(folded["analyses.tsv"])}
        self.assertEqual(ids(folded["analyses.tsv"]), ["A2", "X1", "A3", "N1", "A1"])
        for kept in ("A2", "X1"):
            self.assertEqual({k: v for k, v in after[kept].items() if k != "analysis_index"},
                             {k: v for k, v in before[kept].items() if k != "analysis_index"})
        self.assertEqual(after["X1"]["inclusion_reason"], "excluded: no_build_eligible_rows: fixture")
        self.assertEqual(after["A3"]["inclusion_reason"], increment.removed_reason(1, "fixture"))
        exclusions = table(folded["sidecars/exclusions.tsv"])
        self.assertEqual([(r["analysis_id"], r["reason"]) for r in exclusions],
                         [("X1", "no_build_eligible_rows"), ("A3", increment.removal_code(1))])


    def test_a_rebuild_from_the_rehearsed_bundle_names_each_retained_id_once(self) -> None:
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        scratch = Path(self.registry.parent) / "rebuild"
        scratch.mkdir()
        (scratch / "analyses.tsv").write_text(correction.rehearse(self.load(), 1)["analyses.tsv"], encoding="utf-8")
        manifest.materialise_build_manifest(scratch / "analyses.tsv", scratch / "work.tsv", scratch / "work.json")
        built = table((scratch / "work.tsv").read_text())
        self.assertEqual([r["analysis_id"] for r in built], ["A2", "A3", "A1"])
        self.assertEqual([r["analysis_index"] for r in built], ["0", "1", "2"])
        excluded = json.loads((scratch / "work.json").read_text())
        self.assertIn("X1", json.dumps(excluded))


class TestRepeatedCorrection(CorrectionTestCase):
    def test_a_second_correction_replaces_the_first_and_its_evidence_stays_with_it(self) -> None:
        first = write_correction(self.root, rows=[row("A2")], corrections=[imputation("A2")])
        accept(first)
        published_reserved_stage(self.root, 1, correction.rehearse(self.load(), 1))
        evidence = {p: p.read_bytes() for p in first.rglob("*") if p.is_file()}

        corrected = {**row("A2"), "sample_size_column_exclusion_reason": STUDY_COUNT_REASON}
        second = write_correction(self.root, 2, rows=[corrected], corrections=[study_count("A2")],
                                  evidence="not_applicable")
        accept(second)
        folded = correction.rehearse(self.load(), 2)

        self.assertEqual(ids(folded["analyses.tsv"]), ["A1", "X1", "A3", "A2"])
        a2 = [r for r in table(folded["analyses.tsv"]) if r["analysis_id"] == "A2"]
        self.assertEqual([r["sample_size_column_exclusion_reason"] for r in a2], [STUDY_COUNT_REASON])
        qc = [r["eaf_orientation"] for r in table(folded["sidecars/quality_checks.tsv"]) if r["analysis_id"] == "A2"]
        self.assertEqual(qc, ["not_applicable"])
        self.assertFalse(any(k.startswith(increment.INCREMENTS_DIRNAME) for k in folded))
        # The predecessor's row and evidence stay with the first correction, byte for byte.
        self.assertEqual({p: p.read_bytes() for p in first.rglob("*") if p.is_file()}, evidence)

        published_reserved_stage(self.root, 2, folded)
        self.assertEqual(correction.contract_errors(self.load()), [])
        self.assertTrue(any("declares a correction" in e for e in bundle.check(self.load())))


def published_reserved_stage(bundle_root: Path, number: int, folded: dict[str, str]) -> None:
    """A stand-in for the publication stage #627 owns, in this private fixture only: the fold, marked published."""
    write_texts(bundle_root, folded)
    edit_increment(bundle_root / increment.INCREMENTS_DIRNAME / f"{number:04d}", status="published", published={
        "release_id": f"release-{number}", "source_release_id": f"release-{number - 1}",
        "increment_release_id": f"increment-{number}", "source_fingerprint": {"sha256": "d" * 64},
        "published_at": "2026-12-17T00:00:00Z", "archive": f"replaced/2026121{number}T000000Z",
        "manifest_sha256": "1" * 64, "exclusions_sha256": "2" * 64,
    })


class TestTheRightToReplace(CorrectionTestCase):
    """Only an admitted Analysis is replaced, under its own id, and only as declared."""

    def assert_refused(self, fragment: str, *, rows: list[dict[str, str]], corrections: list[dict[str, Any]],
                       **declaration: Any) -> None:
        shutil.rmtree(self.root / increment.INCREMENTS_DIRNAME, ignore_errors=True)
        write_correction(self.root, rows=rows, corrections=corrections, **declaration)
        with self.assertRaises(correction.CorrectionRefused) as caught:
            correction.rehearse(self.load(), 1)
        self.assertIn(fragment, str(caught.exception))

    def test_an_excluded_audit_row_is_never_re_admitted_by_a_correction(self) -> None:
        self.assert_refused("'X1' is not an admitted Analysis", rows=[row("X1")], corrections=[imputation("X1")])

    def test_an_id_the_bundle_does_not_hold_is_an_add_not_a_correction(self) -> None:
        self.assert_refused("'N9' is not an admitted Analysis", rows=[row("N9")], corrections=[imputation("N9")])

    def test_an_undeclared_replace_beside_a_declared_one_is_refused(self) -> None:
        self.assert_refused("'A2' is already in the bundle", rows=[row("A1"), row("A2")],
                            corrections=[imputation("A1")])


    def test_a_replacement_brings_its_own_row_in_every_sidecar_that_holds_one(self) -> None:
        (self.root / "sidecars/sd_estimation.tsv").write_text("analysis_id\tsd\nA1\t1.0\nA2\t1.1\n")
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        with self.assertRaisesRegex(increment.IncrementError, "takes its own sidecar rows"):
            correction.rehearse(self.load(), 1)
        (self.root / "increments/0001/sidecars/sd_estimation.tsv").write_text("analysis_id\tsd\nA1\t0.9\n")
        folded = correction.rehearse(self.load(), 1)["sidecars/sd_estimation.tsv"]
        self.assertEqual(folded, "analysis_id\tsd\nA2\t1.1\nA1\t0.9\n")

    def test_a_material_change_needs_a_new_store_id(self) -> None:
        for column, value in (("source_file", "/data/source/other.tsv"), ("checksum", "f" * 64),
                              ("sample_size", "2000"), ("source_genome_build", "GRCh37")):
            with self.subTest(column=column):
                self.assert_refused(f"changes {column}", rows=[{**row("A1"), column: value}],
                                    corrections=[imputation("A1")])
        self.assert_refused("new Store ID (ADR 0004)", rows=[row("A1")],
                            corrections=[{**imputation("A1"), "outcome": "material_change"}])


    def test_a_removal_stays_a_drop_and_a_correction_is_never_dropped_beside_itself(self) -> None:
        self.assert_refused("removal is ADR 0045 §2's drop", rows=[row("A1", excluded="no_build_eligible_rows")],
                            corrections=[imputation("A1")])
        self.assert_refused("defect removal is ADR 0045 §2's drop", rows=[row("A1")],
                            corrections=[{**imputation("A1"), "outcome": "defect_removal"}])
        self.assert_refused("drops 'A1', which it also adds", rows=[row("A1")], corrections=[imputation("A1")],
                            drops=[{"analysis_id": "A1", "reason": "fixture", "defect": False}])

    def test_each_correction_is_declared_once_with_its_reviewed_reason_and_admitted_once(self) -> None:
        self.assert_refused("declares a correction of 'A1' twice", rows=[row("A1")],
                            corrections=[imputation("A1"), imputation("A1")])
        self.assert_refused("'A1' has no reviewed reason", rows=[row("A1")],
                            corrections=[{**imputation("A1"), "reason": " "}])
        self.assert_refused("'A1' carries no replacement row", rows=[row("N1")],
                            corrections=[imputation("A1")])
        self.assert_refused("analysis_id 'A1' appears twice", rows=[row("A1"), row("A1")],
                            corrections=[imputation("A1")])
        self.assert_refused("`corrections` must be a list", rows=[row("A1")], corrections={"A1": "x"})  # type: ignore[arg-type]

    def test_only_an_open_increment_is_rehearsed(self) -> None:
        self.assert_refused("only an open increment", rows=[row("A1")], corrections=[imputation("A1")],
                            status="withdrawn")


def study_count(analysis_id: str) -> dict[str, str]:
    return {"analysis_id": analysis_id, "outcome": "study_count_n_excluded", "reason": f"{analysis_id}: reviewed"}


class TestStudyCountN(CorrectionTestCase):
    """OGS-00011's 15: the ID is kept, its study-count N is excluded with a durable reviewed reason per ID."""

    def test_the_replacement_carries_its_reviewed_reason_and_nothing_else_changes(self) -> None:
        corrected = {**row("A2"), "sample_size_column_exclusion_reason": STUDY_COUNT_REASON}
        write_correction(self.root, rows=[corrected], corrections=[study_count("A2")])
        folded = {r["analysis_id"]: r for r in table(correction.rehearse(self.load(), 1)["analyses.tsv"])}
        self.assertEqual(folded["A2"]["sample_size_column_exclusion_reason"], STUDY_COUNT_REASON)
        self.assertEqual({k: v for k, v in folded["A2"].items() if k not in ("analysis_index",
                          "sample_size_column_exclusion_reason")},
                         {k: v for k, v in row("A2").items() if k != "analysis_index"})

    def test_study_count_n_that_remains_or_another_change_is_refused(self) -> None:
        refusals = TestTheRightToReplace.assert_refused
        refusals(self, "study-count N remains", rows=[row("A2")], corrections=[study_count("A2")])
        refusals(self, "changes sample_size", rows=[{
            **row("A2"), "sample_size_column_exclusion_reason": STUDY_COUNT_REASON, "sample_size": "52"}],
            corrections=[study_count("A2")])
        # An imputation correction never sets the exclusion: that is the study-count outcome, reviewed per ID.
        refusals(self, "changes sample_size_column_exclusion_reason", rows=[{
            **row("A2"), "sample_size_column_exclusion_reason": STUDY_COUNT_REASON}],
            corrections=[imputation("A2")])

    def test_a_bundle_without_the_reviewed_reason_column_cannot_take_one(self) -> None:
        shutil.rmtree(self.root)
        self.root = write_bundle(self.registry)
        write_texts(self.root, texts(BASE_ROWS, columns=COLUMNS))
        refusals = TestTheRightToReplace.assert_refused
        refusals(self, "no sample_size_column_exclusion_reason column", rows=[row("A2")],
                 corrections=[study_count("A2")], columns=COLUMNS)


class TestNoRouteAppliesACorrection(CorrectionTestCase):
    """Every ordinary entry point keeps ADR 0045 §2's refusal, and refuses a declared correction too."""

    def test_the_contract_bundle_check_the_amendment_check_and_the_fold_refuse_it(self) -> None:
        materialise_work(self.root, Path(self.registry.parent) / "artifacts")
        for status in ("candidate", "accepted"):
            with self.subTest(status=status):
                shutil.rmtree(self.root / increment.INCREMENTS_DIRNAME, ignore_errors=True)
                directory = write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
                if status == "accepted":
                    accept(directory)

                errors = list(bundle.check(self.load(), registry_root=self.registry))
                self.assertTrue(any("'A1' is already in the bundle" in e for e in errors), errors)
                self.assertTrue(any("declares a correction" in e for e in errors), errors)

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(check_bundles.main(["--registry-root", str(self.registry)]), 1)
                self.assertIn("declares a correction", out.getvalue())

                changes = amendment.increment_changes(self.load(), 1, Path(self.registry.parent) / "artifacts")
                self.assertTrue(any("declares a correction" in c for c in changes), changes)

                with self.assertRaisesRegex(increment.IncrementError, "no route applies one yet"):
                    increment.fold(self.load(), 1)

    def test_no_publication_module_imports_the_rehearsal(self) -> None:
        modules = ("amendment", "increment_plan", "increment_execution", "increment_publication",
                   "increment_recovery", "publish_increment", "register", "release", "run")
        probe = "import sys\n" + "".join(f"import ogstores.{m}\n" for m in modules) + (
            "print('ogstores.correction' in sys.modules)"
        )
        result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "False")

    def test_a_declared_correction_of_new_ids_alone_is_still_refused(self) -> None:
        # Without the refusal, a declaration no reader honours would publish as an ordinary add.
        write_correction(self.root, rows=[row("N1")], corrections=[imputation("N1")])
        errors = list(bundle.check(self.load(), registry_root=self.registry))
        self.assertTrue(any("declares a correction" in e for e in errors), errors)
        with self.assertRaisesRegex(increment.IncrementError, "no route applies one yet"):
            increment.fold(self.load(), 1)


if __name__ == "__main__":
    unittest.main()
