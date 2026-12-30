#!/usr/bin/env python3
"""A same-ID correction, rehearsed in memory only (ADR 0045's 17 December amendment, #626).

The first slice of #626: an Increment Bundle that explicitly declares
`corrections` is checked and folded, in memory, by
`ogstores.correction.rehearse`, through the increment module's one fold.
Nothing is written, and nothing publishes what it returns: every ordinary
entry point (`increment.check`, so `bundle-check` and the amendment check,
and the plain `increment.fold`) refuses an increment that carries a
`corrections` key at all. Acceptance bound to parent and intermediate
fingerprints, the immutable originals, the erratum, publication and manual
recovery belong to #626's later stage after #627's identity guards; the
physical proof to opengwas/opengwasdb#596; the real generator inputs to #618.

Every fixture is synthetic, in a temporary directory, built with the shared
owners in `test_increments.py`. The study-count case uses the generator's own
reviewed-input reader and header owner (`manifest_generation.candidate_workflow`).
"""

from __future__ import annotations

import contextlib
import csv
import functools
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

from manifest_generation import candidate_workflow, check_bundles
from ogstores import amendment, bundle, correction, correction_review, increment, manifest
from test_increments import (
    COLUMNS, STORE_ID, accept, code_of, edit_increment, materialise_work, row, write_hybrid_bundle,
    write_increment, write_texts,
)
from test_increments import publish as publish_increment

REASON_COLUMN = "sample_size_column_exclusion_reason"
#: The two reviewed exclusions #618 already carries: an `n` column of fractions, not a sample size.
FRACTION_REASON = "n column holds values from 0 to 1, not a sample size (ADR 0117 survey)"
STUDY_COUNT_REASON = "n column holds values up to 52 against a sample_size of 1000, a count of studies"
BASE_ROWS = [row("A1"), row("A2"), row("X1", excluded="no_build_eligible_rows"), row("A3")]


def imputation(analysis_id: Any) -> dict[str, Any]:
    return {"analysis_id": analysis_id, "outcome": "imputation_corrected", "reason": f"{analysis_id}: reviewed fix"}


def study_count(analysis_id: str, reason: str = STUDY_COUNT_REASON) -> dict[str, str]:
    """A study-count declaration, its reason the reviewed one by default."""
    return {"analysis_id": analysis_id, "outcome": "study_count_n_excluded", "reason": reason}


def write_correction(bundle_root: Path, number: int = 1, *, rows: list[dict[str, str]], corrections: Any,
                     qc_result: str = "unmeasured", **options: Any) -> Path:
    """An increment carrying `rows` with corrected evidence, declaring `corrections`."""
    return write_increment(bundle_root, number, rows=rows, corrections=corrections, qc_result=qc_result,
                           ancestry=f"EUR {qc_result}", **options)


def table(text: str) -> list[dict[str, str]]:
    """A folded table read at its physical TSV records, as the strict reader reads a file."""
    header, *body = list(csv.reader(io.StringIO(text, newline=""), delimiter="\t", quoting=csv.QUOTE_NONE))
    return [dict(zip(header, r)) for r in body]


def ids(text: str) -> list[str]:
    return [r["analysis_id"] for r in table(text)]


def files(root: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def published_reserved_stage(bundle_root: Path, number: int, folded: dict[str, str]) -> None:
    """A stand-in for the later publication stage, in this private fixture only: the fold, marked published."""
    write_texts(bundle_root, folded)
    edit_increment(bundle_root / increment.INCREMENTS_DIRNAME / f"{number:04d}", status="published", published={
        "release_id": f"release-{number}", "source_release_id": f"release-{number - 1}",
        "increment_release_id": f"increment-{number}", "source_fingerprint": {"sha256": "d" * 64},
        "published_at": "2026-12-17T00:00:00Z", "archive": f"replaced/2026121{number}T000000Z",
        "manifest_sha256": "1" * 64, "exclusions_sha256": "2" * 64,
    })


# ---------------------------------------------------------------------------
# A bundle regenerated from reviewed inputs, through the generator's own owners


def write_reviewed_input(path: Path, reviewed: Mapping[str, str]) -> Mapping[str, str]:
    """The reviewed sample-size-column exclusion table, read back by the generator's own reader."""
    path.write_text("analysis_id\treason\n" + "".join(f"{a}\t{r}\n" for a, r in reviewed.items()), encoding="utf-8")
    return candidate_workflow.read_sample_size_column_exclusions(path)


def regenerated(analysis_id: str, reviewed: Mapping[str, str], **changes: str) -> dict[str, str]:
    """A row as the generator emits it: the reviewed reason where one is listed, else blank."""
    return {**row(analysis_id, **changes), "info_score_threshold": "NaN", "maf_threshold": "NaN",
            REASON_COLUMN: reviewed.get(analysis_id, "")}


def regenerated_columns(rows: list[dict[str, str]]) -> tuple[str, ...]:
    """The header the generator writes for these rows (`candidate_workflow.analyses_columns`)."""
    return candidate_workflow.analyses_columns([], [{"tissue": "", "context": "", **r} for r in rows])


class CorrectionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name)
        self.registry = self.scratch / "stores"
        self.registry.mkdir()
        self.root = write_hybrid_bundle(self.registry, rows=BASE_ROWS)

    def load(self) -> bundle.Bundle:
        return bundle.load(STORE_ID, registry_root=self.registry)

    def refused(self, fragment: str, number: int = 1, **options: Any) -> str:
        with self.assertRaises(correction.CorrectionRefused) as caught:
            correction.rehearse(self.load(), number, **options)
        self.assertIn(fragment, str(caught.exception))
        return str(caught.exception)

    def rewrite(self, *, rows: list[dict[str, str]], corrections: Any, **options: Any) -> Path:
        shutil.rmtree(self.root / increment.INCREMENTS_DIRNAME, ignore_errors=True)
        return write_correction(self.root, rows=rows, corrections=corrections, **options)


class TestTheRehearsal(CorrectionTestCase):
    def test_a_replacement_swaps_the_one_active_row_and_its_sidecars_in_splice_order(self) -> None:
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        before = files(self.root)

        folded = correction.rehearse(self.load(), 1)

        # Kept Analyses keep their relative order and the replaced one follows them, renumbered:
        # ADR 0112 §2's analysis_map, a replace being a drop and an add.
        analyses = table(folded["analyses.tsv"])
        self.assertEqual([r["analysis_id"] for r in analyses], ["A2", "X1", "A3", "A1"])
        self.assertEqual([r["analysis_index"] for r in analyses], ["0", "1", "2", "3"])
        qc = {r["analysis_id"]: r["eaf_orientation"] for r in table(folded["sidecars/quality_checks.tsv"])}
        self.assertEqual(qc, {"A1": "unmeasured", "A2": "passed", "X1": "passed", "A3": "passed"})
        self.assertEqual(ids(folded["sidecars/quality_checks.tsv"]), ["A2", "X1", "A3", "A1"])
        ancestry = [(r["analysis_id"], r["assigned_ancestry"]) for r in table(folded["sidecars/ancestry.tsv"])]
        self.assertEqual(ancestry, [("A2", "EUR"), ("X1", "EUR"), ("A3", "EUR"), ("A1", "EUR unmeasured")])
        # No removal exclusion for an active replacement; the old exclusion stands.
        self.assertEqual(folded["sidecars/exclusions.tsv"], (self.root / "sidecars/exclusions.tsv").read_text())
        self.assertEqual(files(self.root), before)

    def test_it_accepts_nothing_and_holds_an_accepted_correction_to_its_bytes(self) -> None:
        directory = write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        correction.rehearse(self.load(), 1)
        self.assertEqual(increment.get(self.load(), 1).status, "candidate")
        self.assertIsNone(increment.get(self.load(), 1).document["acceptance"])

        accept(directory)
        before = files(self.root)
        self.assertEqual(correction.rehearse(self.load(), 1), correction.rehearse(self.load(), 1))
        self.assertEqual(files(self.root), before)
        edit_increment(directory, corrections=[{**imputation("A1"), "reason": "another reason"}])
        self.refused("changed after the owner accepted it")

    def test_kept_rows_are_unchanged_and_the_old_exclusion_is_still_enforced(self) -> None:
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        folded = correction.rehearse(self.load(), 1)
        before = {r["analysis_id"]: r for r in table((self.root / "analyses.tsv").read_text())}
        after = {r["analysis_id"]: r for r in table(folded["analyses.tsv"])}
        for kept in ("A2", "X1", "A3"):
            self.assertEqual({k: v for k, v in after[kept].items() if k != "analysis_index"},
                             {k: v for k, v in before[kept].items() if k != "analysis_index"})
        self.assertEqual(after["X1"]["exclude_from_build"], "true")
        self.assertEqual([(r["analysis_id"], r["reason"]) for r in table(folded["sidecars/exclusions.tsv"])],
                         [("X1", "no_build_eligible_rows")])

    def test_a_correction_is_never_mixed_with_an_ordinary_add_or_drop(self) -> None:
        self.rewrite(rows=[row("N1"), row("A1")], corrections=[imputation("A1")])
        self.refused("carries only its declared replacements: 'N1' is an ordinary add")
        self.rewrite(rows=[row("A1")], corrections=[imputation("A1")],
                     drops=[{"analysis_id": "A3", "reason": "fixture", "defect": False}])
        self.refused("carries no drops: 'A3' is an ordinary drop")

    def test_eligibility_is_read_from_the_bytes_it_folds(self) -> None:
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        loaded = self.load()
        recipe = self.root / "build.yaml"
        recipe.write_text(recipe.read_text().replace("reference_completed", "observed_only"))
        with self.assertRaisesRegex(correction.CorrectionRefused, "only a Reference-Completed Hybrid"):
            correction.rehearse(loaded, 1)

    def test_every_retained_and_corrected_id_has_exactly_one_active_row(self) -> None:
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, rows=[*BASE_ROWS, row("A2")])
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        self.refused("'A2' has 2 active rows in analyses.tsv; each retained id has exactly one")

    def test_an_id_both_active_and_excluded_fails_every_folded_count(self) -> None:
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, rows=[*BASE_ROWS, row("A2", excluded="no_build_eligible_rows")])
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        refused = self.refused("'A2' is both active and excluded in analyses.tsv")
        self.assertIn("active 'A2' has an exclusion row in sidecars/exclusions.tsv", refused)
        self.assertIn("sidecars/quality_checks.tsv has 2 rows for 'A2'", refused)

    def test_a_line_separator_inside_a_retained_field_stays_in_its_row(self) -> None:
        shutil.rmtree(self.root)
        pasted = "/data/source/A2\u2028pasted.tsv"
        self.root = write_hybrid_bundle(self.registry, rows=[row("A1"), {**row("A2"), "source_file": pasted},
                                                              row("X1", excluded="no_build_eligible_rows"), row("A3")])
        self.assertEqual(bundle.read_sidecar_rows(self.root / "analyses.tsv")[1][1][increment._read_table(
            self.root / "analyses.tsv")[0].index("source_file")], pasted)
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        folded = correction.rehearse(self.load(), 1)
        (self.scratch / "analyses.tsv").write_text(folded["analyses.tsv"], encoding="utf-8")
        header, body = bundle.read_sidecar_rows(self.scratch / "analyses.tsv")
        self.assertEqual([r[header.index("analysis_id")] for r in body], ["A2", "X1", "A3", "A1"])
        self.assertEqual(body[0][header.index("source_file")], pasted)
        manifest.materialise_build_manifest(self.scratch / "analyses.tsv", self.scratch / "work.tsv",
                                            self.scratch / "work.json")

    def test_a_folded_table_the_strict_reader_refuses_is_never_returned(self) -> None:
        # The guard behind the fold: a row cut in two (the old splitlines fold) refuses, not returns.
        write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        fold = increment._fold

        def cut(*args: Any) -> dict[str, str]:
            texts = fold(*args)
            return {**texts, "analyses.tsv": texts["analyses.tsv"].replace("\tA2\t", "\tA2\n", 1)}

        with mock.patch.object(increment, "_fold", cut):
            self.refused("the folded analyses.tsv is not a strict TSV")

    def test_a_rebuild_from_the_rehearsed_bundle_names_each_retained_id_once(self) -> None:
        write_correction(self.root, rows=[row("A3"), row("A1")], corrections=[imputation("A3"), imputation("A1")])
        (self.scratch / "analyses.tsv").write_text(correction.rehearse(self.load(), 1)["analyses.tsv"])
        manifest.materialise_build_manifest(self.scratch / "analyses.tsv", self.scratch / "work.tsv",
                                            self.scratch / "work.json")
        built = table((self.scratch / "work.tsv").read_text())
        self.assertEqual([(r["analysis_id"], r["analysis_index"]) for r in built],
                         [("A2", "0"), ("A3", "1"), ("A1", "2")])
        self.assertIn("X1", (self.scratch / "work.json").read_text())


class TestOrdinaryEntryPointsRefuseEveryDeclaration(CorrectionTestCase):
    """ADR 0045 §2's refusals stand, and a `corrections` key refuses by its presence alone."""

    def test_the_contract_bundle_check_the_amendment_check_and_the_fold_refuse_it(self) -> None:
        materialise_work(self.root, self.scratch / "artifacts")
        for status in ("candidate", "accepted"):
            with self.subTest(status=status):
                directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
                if status == "accepted":
                    accept(directory)
                errors = list(bundle.check(self.load(), registry_root=self.registry))
                self.assertTrue(any("'A1' is already in the bundle" in e for e in errors), errors)
                self.assertTrue(any("declares a correction" in e for e in errors), errors)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(check_bundles.main(["--registry-root", str(self.registry)]), 1)
                self.assertIn("declares a correction", out.getvalue())
                changes = amendment.increment_changes(self.load(), 1, self.scratch / "artifacts")
                self.assertTrue(any("declares a correction" in c for c in changes), changes)
                with self.assertRaisesRegex(increment.IncrementError, "declares a correction"):
                    increment.fold(self.load(), 1)

    def test_any_corrections_key_refuses_whatever_its_value(self) -> None:
        # Without this, a declaration no reader honours would publish as an ordinary add.
        for value in (None, [], {}, "N1", {"N1": "x"}, [imputation("N1")]):
            with self.subTest(value=value):
                self.rewrite(rows=[row("N1")], corrections=value)
                errors = increment.check(self.load())
                self.assertTrue(any("declares a correction" in e for e in errors), errors)
                with self.assertRaisesRegex(increment.IncrementError, "declares a correction"):
                    increment.fold(self.load(), 1)

    def test_the_fold_takes_no_replacement_from_its_caller(self) -> None:
        write_correction(self.root, rows=[{**row("A1"), "sample_size": "2000"}, row("A2")],
                         corrections=[{**imputation("A1"), "reason": ""}])
        with self.assertRaises(TypeError):
            increment.fold(self.load(), 1, replacing={"A1"})  # type: ignore[call-arg]

    def test_no_publication_module_imports_or_folds_the_rehearsal(self) -> None:
        modules = ("amendment", "increment_plan", "increment_execution", "increment_publication",
                   "increment_recovery", "publish_increment", "register", "release", "run",
                   # #626's publication route reviews the physical release, never the in-memory rehearsal.
                   "correction_review", "publish_correction")
        probe = "import sys\n" + "".join(f"import ogstores.{m}\n" for m in modules) + (
            "print('ogstores.correction' in sys.modules)"
        )
        result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "False")
        source = Path(increment.__file__).parent
        callers = sorted(p.name for p in source.rglob("*.py")
                         if re.search(r"\b_fold\(|correction\.rehearse", p.read_text(encoding="utf-8"))
                         and p.name not in ("increment.py", "correction.py"))
        self.assertEqual(callers, [])


class TestTheDeclaration(CorrectionTestCase):
    """Each declaration is exactly `{analysis_id, outcome, reason}`, read without coercion."""

    def test_a_malformed_declaration_refuses_by_name_never_by_a_python_error(self) -> None:
        for corrections, fragment in (
            ([{**imputation("A1"), "outcome": []}], "outcome must be a string"),
            ([{**imputation("A1"), "predecessor": "x"}], "unknown key 'predecessor'"),
            ([{**imputation("A1"), "analysis_id": 1}], "analysis_id must be a non-empty string"),
            ([{"analysis_id": "A1", "outcome": "imputation_corrected"}], "missing 'reason'"),
            ([{**imputation("A1"), "reason": " "}], "reason must be a non-empty string"),
            (None, "`corrections` must be a non-empty list"),
            ([], "`corrections` must be a non-empty list"),
            ({"A1": "x"}, "`corrections` must be a non-empty list"),
            (["A1"], "each correction must be a mapping"),
            ([imputation("A1"), imputation("A1")], "declares a correction of 'A1' twice"),
            ([{**imputation("A1"), "outcome": "renamed"}], "outcome 'renamed' is not one of"),
        ):
            with self.subTest(corrections=corrections):
                self.rewrite(rows=[row("A1")], corrections=corrections)
                self.refused(fragment)

    def test_a_repeated_key_refuses_before_parsing_collapses_it(self) -> None:
        # PyYAML keeps the last of two equal keys: an earlier `defect_removal` would vanish unseen.
        declared = "  outcome: imputation_corrected\n"
        for repeat, fragment in (
            (lambda t: t.replace(declared, "  outcome: defect_removal\n" + declared), "'outcome' twice"),
            (lambda t: t.replace("corrections:\n", "corrections: null\ncorrections:\n"), "'corrections' twice"),
        ):
            with self.subTest(fragment=fragment):
                directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
                accept(directory)
                path = directory / increment.INCREMENT_FILE
                path.write_text(repeat(path.read_text()))  # after acceptance: the collapsed digest still matches
                self.refused(fragment)
                self.assertTrue(any(fragment in e for e in increment.check(self.load())))

    def test_a_key_repeated_through_a_yaml_merge_refuses_the_digest_and_the_rehearsal(self) -> None:
        # Each edit collapses, in plain YAML, to the declaration the owner accepted: only the strict read tells.
        outcome, entry = "  outcome: imputation_corrected\n", "- analysis_id: A1\n  outcome: imputation_corrected\n"
        listed = "[{analysis_id: A1, outcome: imputation_corrected, reason: 'A1: reviewed fix'}]"
        block = "corrections:\n" + entry + "  reason: 'A1: reviewed fix'\n"
        for name, repeat, fragment in (
            ("in a merged entry", lambda t: t.replace(
                outcome, "  <<: {outcome: defect_removal, outcome: imputation_corrected}\n"), "'outcome' twice"),
            ("merged under an entry's own", lambda t: t.replace(
                outcome, "  <<: {outcome: defect_removal}\n" + outcome), "'outcome' twice"),
            ("across an entry's merge list", lambda t: t.replace(
                outcome, "  <<: [{outcome: imputation_corrected}, {outcome: defect_removal}]\n"), "'outcome' twice"),
            ("merged under the root's own", lambda t: t.replace(
                "corrections:\n", "<<: {corrections: null}\ncorrections:\n"), "'corrections' twice"),
            ("in a merged root", lambda t: t.replace(
                block, f"<<: {{corrections: null, corrections: {listed}}}\n"), "'corrections' twice"),
            ("in a nested merge", lambda t: t.replace(
                block, f"<<: {{<<: {{corrections: null}}, corrections: {listed}}}\n"), "'corrections' twice"),
        ):
            with self.subTest(name):
                directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
                accept(directory)
                path = directory / increment.INCREMENT_FILE
                text = path.read_text()
                path.write_text(repeat(text))
                self.assertNotEqual(path.read_text(), text)
                with self.assertRaises(increment.IncrementError) as caught:
                    increment.content_sha256(directory)
                self.assertIn(fragment, str(caught.exception))
                self.refused(fragment)

    def test_a_key_yaml_reads_through_its_tag_is_counted_as_written_without_a_merge(self) -> None:
        # SafeLoader reads a `!!value` key as the plain string key, merge or not: the strict read counts it so.
        outcome = "  outcome: imputation_corrected\n"
        block = "corrections:\n- analysis_id: A1\n" + outcome + "  reason: 'A1: reviewed fix'\n"
        for name, repeat, fragment in (
            ("in an entry", lambda t: t.replace(outcome, "  !!value outcome: defect_removal\n" + outcome),
             "'outcome' twice"),
            ("in an entry a root merge brings", lambda t: t.replace(block, (
                "<<: {corrections: [{!!value outcome: defect_removal, analysis_id: A1,"
                " outcome: imputation_corrected, reason: 'A1: reviewed fix'}]}\n")), "'outcome' twice"),
            ("at the root", lambda t: t.replace("corrections:\n", "!!value corrections: null\ncorrections:\n"),
             "'corrections' twice"),
        ):
            with self.subTest(name):
                directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
                accept(directory)
                path = directory / increment.INCREMENT_FILE
                text = path.read_text()
                path.write_text(repeat(text))
                self.assertNotEqual(path.read_text(), text)
                with self.assertRaises(increment.IncrementError) as caught:
                    increment.content_sha256(directory)
                self.assertIn(fragment, str(caught.exception))
                self.refused(fragment)

    def test_a_key_yaml_constructs_from_a_tagged_node_is_counted_as_the_key_it_reads_as(self) -> None:
        # SafeLoader constructs `? !!str {=: k}` as the string `k`: the strict read counts what YAML constructs.
        outcome = "  outcome: imputation_corrected\n"
        block = "corrections:\n- analysis_id: A1\n" + outcome + "  reason: 'A1: reviewed fix'\n"
        conflicting = "[{analysis_id: A1, outcome: defect_removal, reason: 'A1: reviewed fix'}]"
        for name, repeat, fragment in (
            ("at the root", lambda t: t.replace("corrections:\n", "? !!str {=: corrections}\n: null\ncorrections:\n"),
             "'corrections' twice"),
            ("in a root merge", lambda t: t.replace(
                "corrections:\n", f"<<: {{? !!str {{=: corrections}} : {conflicting}}}\ncorrections:\n"),
             "'corrections' twice"),
            ("in an entry", lambda t: t.replace(outcome, "  ? !!str {=: outcome}\n  : defect_removal\n" + outcome),
             "'outcome' twice"),
            ("in an entry's merge", lambda t: t.replace(
                outcome, "  <<: {? !!str {=: outcome} : defect_removal}\n" + outcome), "'outcome' twice"),
            ("in an entry under a constructed root", lambda t: t.replace(block, (
                "? !!str {=: corrections}\n: [{analysis_id: A1, outcome: defect_removal,"
                " outcome: imputation_corrected, reason: 'A1: reviewed fix'}]\n")), "'outcome' twice"),
        ):
            with self.subTest(name):
                directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
                accept(directory)
                path = directory / increment.INCREMENT_FILE
                text = path.read_text()
                path.write_text(repeat(text))
                self.assertNotEqual(path.read_text(), text)
                with self.assertRaises(increment.IncrementError) as caught:
                    increment.content_sha256(directory)
                self.assertIn(fragment, str(caught.exception))
                self.refused(fragment)

    def test_the_digest_refuses_an_unreadable_declaration_rather_than_hash_its_error(self) -> None:
        for name, text, fragment in (
            ("a repeated key", None, "'outcome' twice"),
            ("broken YAML", "corrections: [\n", "cannot be read"),
            ("not a mapping", "- corrections\n", "expected a YAML mapping"),
            ("an unhashable key in a correction", "corrections:\n- ? [outcome]\n  : defect_removal\n",
             "found unhashable key"),
        ):
            with self.subTest(name):
                directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
                path = directory / increment.INCREMENT_FILE
                path.write_text(text if text is not None else path.read_text().replace(
                    "  outcome: imputation_corrected\n",
                    "  outcome: defect_removal\n  outcome: imputation_corrected\n"))
                with self.assertRaises(increment.IncrementError) as caught:
                    increment.content_sha256(directory)
                self.assertIn(fragment, str(caught.exception))

    def test_the_digest_refuses_an_increment_without_its_declaration(self) -> None:
        # A staging copy fingerprinted before increment.yaml arrives is not the increment the owner reviews.
        directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
        (directory / increment.INCREMENT_FILE).unlink()
        with self.assertRaises(increment.IncrementError) as caught:
            increment.content_sha256(directory)
        self.assertIn("has no increment.yaml", str(caught.exception))
        self.refused("has no increment.yaml")

    def test_an_unambiguous_merge_keeps_the_accepted_digest_and_folds(self) -> None:
        directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
        accept(directory)
        path = directory / increment.INCREMENT_FILE
        # The digest this accepted fixture has carried since before the strict read (e9784acd).
        accepted = "558a9fa0b709781c6a938420b6be797aa3e99d75e88ef2792b39992ac7d9651c"
        self.assertEqual(increment.content_sha256(directory), accepted)
        text = path.read_text()
        for name, merged in (
            ("an entry's merged reason", text.replace("  reason: 'A1: reviewed fix'\n",
                                                      "  <<: {reason: 'A1: reviewed fix'}\n")),
            ("a merged root", text.replace(
                "corrections:\n- analysis_id: A1\n  outcome: imputation_corrected\n  reason: 'A1: reviewed fix'\n",
                "<<: {corrections: [{analysis_id: A1, outcome: imputation_corrected, reason: 'A1: reviewed fix'}]}\n")),
            ("an ordinary key merged under its own", text.replace(
                "reason: fixture increment\n",
                "<<: {reason: first, store_id: elsewhere}\nreason: fixture increment\n")),
            ("an entry's tagged key", text.replace("  outcome: imputation_corrected\n",
                                                   "  !!value outcome: imputation_corrected\n")),
            ("a tagged root", text.replace("corrections:\n", "!!value corrections:\n")),
            ("an ordinary key tagged under its own", text.replace(
                "reason: fixture increment\n", "!!value reason: first\nreason: fixture increment\n")),
            ("an entry's constructed key", text.replace("  outcome: imputation_corrected\n",
                                                        "  ? !!str {=: outcome}\n  : imputation_corrected\n")),
            ("a constructed root", text.replace("corrections:\n", "? !!str {=: corrections}\n:\n")),
            ("a constructed key in a merged root", text.replace(
                "corrections:\n- analysis_id: A1\n  outcome: imputation_corrected\n  reason: 'A1: reviewed fix'\n",
                "<<: {? !!str {=: corrections} : [{analysis_id: A1, ? !!str {=: outcome} : imputation_corrected,"
                " reason: 'A1: reviewed fix'}]}\n")),
        ):
            with self.subTest(name):
                self.assertNotEqual(merged, text)
                path.write_text(merged)
                self.assertEqual(increment.content_sha256(directory), accepted)
                self.assertEqual(ids(correction.rehearse(self.load(), 1)["analyses.tsv"]), ["A2", "X1", "A3", "A1"])

    def test_an_ordinary_declaration_keeps_yaml_s_usual_reading(self) -> None:
        directory = write_increment(self.root, rows=[row("N1")])
        path = directory / increment.INCREMENT_FILE
        path.write_text(path.read_text().replace("reason: fixture increment\n",
                                                 "reason: first\nreason: fixture increment\n"))
        self.assertEqual(increment.get(self.load(), 1).document["reason"], "fixture increment")
        self.assertEqual(increment.check(self.load()), [])

    def test_each_correction_has_one_admitted_replacement_row(self) -> None:
        self.rewrite(rows=[row("N1")], corrections=[imputation("A1")])
        self.refused("'A1' carries no replacement row")
        self.rewrite(rows=[row("A1"), row("A1")], corrections=[imputation("A1")])
        self.refused("analysis_id 'A1' appears twice")

    def test_only_an_open_increment_is_rehearsed(self) -> None:
        self.rewrite(rows=[row("A1")], corrections=[imputation("A1")], status="withdrawn")
        self.refused("only an open increment")


class TestTheRightToReplace(CorrectionTestCase):
    """Only an admitted Analysis is replaced, under its own id, and only as declared."""

    def test_an_excluded_audit_row_or_a_new_id_is_never_admitted_by_a_correction(self) -> None:
        for analysis_id in ("X1", "N9"):
            with self.subTest(analysis_id=analysis_id):
                self.rewrite(rows=[row(analysis_id)], corrections=[imputation(analysis_id)])
                self.refused(f"{analysis_id!r} is not an admitted Analysis")

    def test_an_undeclared_replace_beside_a_declared_one_is_refused(self) -> None:
        self.rewrite(rows=[row("A1"), row("A2")], corrections=[imputation("A1")])
        self.refused("'A2' is already in the bundle")

    def test_a_removal_stays_a_drop(self) -> None:
        self.rewrite(rows=[row("A1", excluded="no_build_eligible_rows")], corrections=[imputation("A1")])
        self.refused("a removal is ADR 0045 §2's drop")
        self.rewrite(rows=[row("A1")], corrections=[{**imputation("A1"), "outcome": "defect_removal"}])
        self.refused("a defect removal is ADR 0045 §2's drop")
        self.rewrite(rows=[row("A1")], corrections=[imputation("A1")],
                     drops=[{"analysis_id": "A1", "reason": "fixture", "defect": False}])
        self.refused("drops 'A1', which it also adds")

    def test_a_material_change_needs_a_new_store_id(self) -> None:
        for column, value in (("source_file", "/data/source/other.tsv"), ("checksum", "f" * 64),
                              ("source_genome_build", "GRCh37")):
            with self.subTest(column=column):
                self.rewrite(rows=[{**row("A1"), column: value}], corrections=[imputation("A1")])
                self.refused(f"changes {column}, a material change: a new Store ID (ADR 0004)")
        self.rewrite(rows=[row("A1")], corrections=[{**imputation("A1"), "outcome": "material_change"}])
        self.refused("new Store ID (ADR 0004)")

    def test_the_headline_sample_size_is_kept_and_is_no_material_change(self) -> None:
        for column, value in (("sample_size", "2000"), ("sample_size_kind", "case_control")):
            with self.subTest(column=column):
                self.rewrite(rows=[{**row("A1"), column: value}], corrections=[imputation("A1")])
                message = self.refused(f"changes {column}: a correction keeps the headline sample size")
                self.assertNotIn("new Store ID", message)

    def test_another_changed_column_is_unsupported_not_material(self) -> None:
        self.rewrite(rows=[{**row("A1"), "original_sd_method": "estimated"}], corrections=[imputation("A1")])
        message = self.refused("changes original_sd_method, which no correction outcome changes")
        self.assertNotIn("new Store ID", message)

    def test_an_effect_scale_correction_is_never_an_increments(self) -> None:
        # ADR 0046 §10: a rescale is its own release, made by the engine and published alone.
        scaled = {**row("A1"), "stored_effect_scale": "log_or", "original_effect_scale": "log_or"}
        self.rewrite(rows=[scaled], corrections=[{**imputation("A1"), "outcome": "effect_scale_corrected"}])
        self.refused("an effect-scale correction is its own release: `opengwasdb rescale-effects` makes it and "
                     "`publish-correction` publishes it, never an Increment (ADR 0046 §10)")
        # The two existing outcomes still refuse every scale and headline sample-size change.
        self.rewrite(rows=[scaled], corrections=[imputation("A1")])
        self.refused("changes stored_effect_scale, which no correction outcome changes")


class TestSidecarsAgreeById(CorrectionTestCase):
    """A replacement takes its own active sidecar rows, and nothing else's."""

    def test_it_brings_its_own_row_in_every_sidecar_that_holds_one(self) -> None:
        (self.root / "sidecars/sd_estimation.tsv").write_text("analysis_id\tsd\nA1\t1.0\nA2\t1.1\n")
        directory = write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        self.refused("sidecars/sd_estimation.tsv has no row for replaced 'A1'")
        (directory / "sidecars/sd_estimation.tsv").write_text("analysis_id\tsd\nA1\t0.9\n")
        self.assertEqual(correction.rehearse(self.load(), 1)["sidecars/sd_estimation.tsv"],
                         "analysis_id\tsd\nA2\t1.1\nA1\t0.9\n")

    def test_a_duplicate_or_another_analysiss_row_refuses(self) -> None:
        for content, fragment in (
            ("analysis_id\tassigned_ancestry\nA1\tEUR\nA1\tAFR\n", "two rows for 'A1'"),
            ("analysis_id\tassigned_ancestry\nA1\tEUR\nA2\tAFR\n", "names 'A2', which is not one of its rows"),
        ):
            with self.subTest(fragment=fragment):
                directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
                (directory / "sidecars/ancestry.tsv").write_text(content)
                self.refused(fragment)

    def test_an_active_replacement_carries_no_exclusion(self) -> None:
        directory = self.rewrite(rows=[row("A1")], corrections=[imputation("A1")])
        (directory / "sidecars/exclusions.tsv").write_text(
            "analysis_id\tsource_analysis_id\tcategory\treason\tdetail\texclude_from_build\n"
            "A1\tA1\tincrement_drop\tfalse\t\ttrue\n")
        self.refused("an active replacement carries no exclusion: 'A1'")

    def test_the_target_identity_is_unchanged(self) -> None:
        (self.root / "sidecars/analysis_targets.tsv").write_text("analysis_id\ttarget_ids\nA1\tENSG00000000001\n")
        directory = write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        (directory / "sidecars/analysis_targets.tsv").write_text("analysis_id\ttarget_ids\nA1\tENSG00000000002\n")
        self.refused("changes its row in sidecars/analysis_targets.tsv")
        (directory / "sidecars/analysis_targets.tsv").write_text("analysis_id\ttarget_ids\nA1\tENSG00000000001\n")
        correction.rehearse(self.load(), 1)

    def test_the_source_identity_is_checked_across_sidecars_not_only_against_an_old_row(self) -> None:
        (self.root / "sidecars/sd_estimation.tsv").write_text(
            "analysis_id\tsource_analysis_id\tsd\nA1\tS-A1\t1.0\nA2\tS-A2\t1.1\n")
        (self.root / "sidecars/sparse_regions.tsv").write_text(
            "analysis_id\tsource_analysis_id\tregion\nA2\tS-A2\t2:1-2\n")
        directory = write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        (directory / "sidecars/sd_estimation.tsv").write_text("analysis_id\tsource_analysis_id\tsd\nA1\tS-A1\t0.9\n")
        (directory / "sidecars/sparse_regions.tsv").write_text(
            "analysis_id\tsource_analysis_id\tregion\nA1\tOTHER\t5:1-2\n")
        self.refused("correction 'A1' changes source_analysis_id in sidecars/sparse_regions.tsv")
        (directory / "sidecars/sparse_regions.tsv").write_text(
            "analysis_id\tsource_analysis_id\tregion\nA1\tS-A1\t5:1-2\n")
        correction.rehearse(self.load(), 1)

    def test_an_identity_with_no_predecessor_to_check_against_is_refused(self) -> None:
        (self.root / "sidecars/sparse_regions.tsv").write_text(
            "analysis_id\tsource_analysis_id\tregion\nA2\tS-A2\t2:1-2\n")
        directory = write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        (directory / "sidecars/sparse_regions.tsv").write_text(
            "analysis_id\tsource_analysis_id\tregion\nA1\tOTHER\t5:1-2\n")
        self.refused("its source_analysis_id cannot be checked against its predecessor")

    def test_a_sidecar_with_several_rows_per_analysis_keeps_every_other_row(self) -> None:
        (self.root / "sidecars/sparse_regions.tsv").write_text(
            "analysis_id\tregion\nA1\t1:1-2\nA2\t2:1-2\nA1\t3:1-2\nA2\t4:1-2\n")
        directory = write_correction(self.root, rows=[row("A1")], corrections=[imputation("A1")])
        (directory / "sidecars/sparse_regions.tsv").write_text("analysis_id\tregion\nA1\t5:1-2\nA1\t6:1-2\nA1\t7:1-2\n")
        self.assertEqual(correction.rehearse(self.load(), 1)["sidecars/sparse_regions.tsv"],
                         "analysis_id\tregion\nA2\t2:1-2\nA2\t4:1-2\nA1\t5:1-2\nA1\t6:1-2\nA1\t7:1-2\n")


class TestRepeatedCorrection(CorrectionTestCase):
    def publish_first(self) -> Path:
        first = write_correction(self.root, rows=[row("A2")], corrections=[imputation("A2")])
        accept(first)
        published_reserved_stage(self.root, 1, correction.rehearse(self.load(), 1))
        return first

    def test_a_second_correction_replaces_the_first_and_its_evidence_stays_with_it(self) -> None:
        first = self.publish_first()
        evidence = files(first)
        second = write_correction(self.root, 2, rows=[row("A2")], corrections=[imputation("A2")],
                                  qc_result="not_applicable")
        accept(second)
        folded = correction.rehearse(self.load(), 2)

        self.assertEqual(ids(folded["analyses.tsv"]), ["A1", "X1", "A3", "A2"])
        ancestry = [r["assigned_ancestry"] for r in table(folded["sidecars/ancestry.tsv"]) if r["analysis_id"] == "A2"]
        self.assertEqual(ancestry, ["EUR not_applicable"])
        self.assertFalse(any(k.startswith(increment.INCREMENTS_DIRNAME) for k in folded))
        self.assertEqual(files(first), evidence)

        published_reserved_stage(self.root, 2, folded)
        self.assertEqual(correction.contract_errors(self.load()), [])
        self.assertTrue(any("declares a correction" in e for e in increment.check(self.load())))

    def test_an_active_predecessor_changed_after_its_correction_refuses(self) -> None:
        self.publish_first()
        ancestry = self.root / "sidecars/ancestry.tsv"
        ancestry.write_text(ancestry.read_text().replace("A2\tEUR unmeasured", "A2\tAFR unrelated"))
        write_correction(self.root, 2, rows=[row("A2")], corrections=[imputation("A2")])
        self.refused("'A2' in sidecars/ancestry.tsv is not increment 0001's", 2)

    def test_supersession_needs_the_actual_replacement_row_not_the_declaration_alone(self) -> None:
        self.publish_first()
        ancestry = self.root / "sidecars/ancestry.tsv"
        ancestry.write_text(ancestry.read_text().replace("A2\tEUR unmeasured", "A2\tAFR unrelated"))
        # A published 0002 declaring A2 that carries only N1: it supersedes nothing.
        second = write_correction(self.root, 2, rows=[row("N1")], corrections=[imputation("A2")], status="published")
        self.assertTrue(second.is_dir())
        errors = correction.contract_errors(self.load())
        self.assertTrue(any("'A2' in sidecars/ancestry.tsv is not increment 0001's" in e for e in errors), errors)
        self.assertTrue(any("increment 0002 carries only its declared replacements" in e for e in errors), errors)

    def test_a_repeated_correction_keeps_one_history_entry_per_id(self) -> None:
        self.publish_first()
        second = write_correction(self.root, 2, rows=[row("A2")], corrections=[imputation("A2")],
                                  qc_result="not_applicable")
        accept(second)
        folded = correction.rehearse(self.load(), 2)
        for name in ("analyses.tsv", "sidecars/quality_checks.tsv", "sidecars/ancestry.tsv"):
            self.assertEqual(ids(folded[name]).count("A2"), 1, name)
        self.assertNotIn("A2", ids(folded["sidecars/exclusions.tsv"]))

    def test_a_historical_declaration_is_checked_before_it_supersedes(self) -> None:
        for broken, fragment in (
            ([{**imputation("A2"), "outcome": "defect_removal", "reason": ""}], "increment 0001: correction 'A2'"),
            (None, "increment 0001: `corrections` must be a non-empty list"),
        ):
            with self.subTest(fragment=fragment):
                shutil.rmtree(self.root)
                self.root = write_hybrid_bundle(self.registry, rows=BASE_ROWS)
                first = self.publish_first()
                edit_increment(first, corrections=broken)
                write_correction(self.root, 2, rows=[row("A2")], corrections=[imputation("A2")])
                self.refused(fragment, 2)


class TestAWithdrawnCorrection(CorrectionTestCase):
    """A withdrawn correction is audited history: it never blocks the next increment, and never acts.

    ADR 0045 §3 opens increment n+1 once n is withdrawn, and keeps n. Only the
    ids its well-formed declaration names and its rows actually carry are
    spared §2's collision check, so it can be kept. It confers no right to
    replace and supersedes nothing.
    """

    def withdraw_first(self, rows: list[dict[str, str]] | None = None,
                       corrections: Any = None) -> Path:
        first = write_correction(self.root, rows=rows or [row("A1")],
                                 corrections=corrections or [imputation("A1")], qc_result="not_applicable")
        if rows is None and corrections is None:
            correction.rehearse(self.load(), 1)  # it was rehearsable, and is withdrawn all the same
        edit_increment(first, status="withdrawn")
        return first

    def test_an_unrelated_correction_rehearses_after_a_withdrawn_one(self) -> None:
        first = self.withdraw_first()
        evidence = files(first)
        write_correction(self.root, 2, rows=[row("A3")], corrections=[imputation("A3")])

        folded = correction.rehearse(self.load(), 2)

        self.assertEqual(ids(folded["analyses.tsv"]), ["A1", "A2", "X1", "A3"])
        # The withdrawn replacement of A1 supersedes nothing: A1 keeps the bundle's own evidence.
        a1 = [r for r in table(folded["sidecars/quality_checks.tsv"]) if r["analysis_id"] == "A1"]
        held = table((self.root / "sidecars/quality_checks.tsv").read_text())
        bundled = [r for r in held if r["analysis_id"] == "A1"]
        self.assertEqual(a1, bundled)
        self.assertNotIn("A1", ids(folded["sidecars/exclusions.tsv"]))
        self.assertEqual(files(first), evidence)
        self.assertEqual(correction.contract_errors(self.load()), [])

    def test_the_same_id_is_corrected_again_after_its_withdrawn_correction(self) -> None:
        self.withdraw_first()
        write_correction(self.root, 2, rows=[row("A1")], corrections=[imputation("A1")])

        folded = correction.rehearse(self.load(), 2)

        self.assertEqual(ids(folded["analyses.tsv"]), ["A2", "X1", "A3", "A1"])
        ancestry = [r["assigned_ancestry"] for r in table(folded["sidecars/ancestry.tsv"]) if r["analysis_id"] == "A1"]
        self.assertEqual(ancestry, ["EUR unmeasured"])  # increment 0002's evidence, never the withdrawn 0001's

    def test_only_its_declared_and_carried_ids_are_spared_the_collision_check(self) -> None:
        for rows, corrections, refused in (
            ([row("A1"), row("A2")], [imputation("A1")], "'A2' is already in the bundle"),
            ([row("A1")], [imputation("A2")], "'A1' is already in the bundle"),
        ):
            with self.subTest(refused=refused):
                shutil.rmtree(self.root)
                self.root = write_hybrid_bundle(self.registry, rows=BASE_ROWS)
                self.withdraw_first(rows, corrections)
                write_correction(self.root, 2, rows=[row("A3")], corrections=[imputation("A3")])
                self.refused(refused, 2)

    def test_a_withdrawn_mixture_is_history_not_a_live_refusal(self) -> None:
        # Withdrawal is the remedy for a refused mixture; its new id is as free as an ordinary withdrawn add's.
        self.withdraw_first([row("A1"), row("N1")], [imputation("A1")])
        write_correction(self.root, 2, rows=[row("A3")], corrections=[imputation("A3")])
        self.assertEqual(ids(correction.rehearse(self.load(), 2)["analyses.tsv"]), ["A1", "A2", "X1", "A3"])

    def test_its_declaration_is_still_held_to_its_exact_shape(self) -> None:
        first = self.withdraw_first()
        edit_increment(first, corrections=[{**imputation("A1"), "outcome": "defect_removal"}])
        write_correction(self.root, 2, rows=[row("A3")], corrections=[imputation("A3")])
        self.refused("increment 0001: correction 'A1': a defect_removal", 2)

    def test_it_is_never_rehearsed_and_every_route_still_refuses_it(self) -> None:
        self.withdraw_first()
        self.refused("only an open increment", 1)
        write_correction(self.root, 2, rows=[row("A3")], corrections=[imputation("A3")])
        errors = increment.check(self.load())
        for fragment in ("increment 0001 declares a correction", "increment 0001: analysis_id 'A1' is already",
                         "increment 0002 declares a correction", "increment 0002: analysis_id 'A3' is already"):
            self.assertTrue(any(fragment in e for e in errors), (fragment, errors))
        with self.assertRaisesRegex(increment.IncrementError, "declares a correction"):
            increment.fold(self.load(), 2)

    def test_an_ordinary_add_after_it_is_still_held_to_section_2(self) -> None:
        self.withdraw_first()
        write_increment(self.root, 2, rows=[row("A1")])
        errors = correction.contract_errors(self.load())
        self.assertTrue(any("increment 0002: analysis_id 'A1' is already in the bundle" in e for e in errors), errors)

    def publish_ordinary(self, number: int, analysis_id: str) -> None:
        """An ordinary add, accepted and folded by the plain fold, recorded published by the stand-in stage."""
        accept(write_increment(self.root, number, rows=[row(analysis_id)]))
        published_reserved_stage(self.root, number, increment.fold(self.load(), number))

    def test_a_withdrawn_new_add_stays_free_after_a_later_ordinary_publication_admits_it(self) -> None:
        self.withdraw_first([row("A1"), row("N1")], [imputation("A1")])
        self.publish_ordinary(2, "N1")
        write_correction(self.root, 3, rows=[row("A2")], corrections=[imputation("A2")])

        folded = correction.rehearse(self.load(), 3)

        self.assertEqual(ids(folded["analyses.tsv"]), ["A1", "X1", "A3", "N1", "A2"])

    def test_a_later_row_frees_nothing_unless_it_is_a_verified_ordinary_admission(self) -> None:
        # Unverified: the bundle's N1 is not the row published 0002 admitted, so 0002 proves nothing.
        self.withdraw_first([row("A1"), row("N1")], [imputation("A1")])
        self.publish_ordinary(2, "N1")
        analyses = self.root / increment.ANALYSES_FILE
        analyses.write_text(analyses.read_text().replace("/data/source/N1.tsv", "/data/source/other.tsv"))
        write_correction(self.root, 3, rows=[row("A2")], corrections=[imputation("A2")])
        self.refused("increment 0001: analysis_id 'N1' is already in the bundle", 3)

    def test_an_earlier_publication_never_frees_an_id_held_when_it_was_withdrawn(self) -> None:
        self.publish_ordinary(1, "N1")
        second = write_correction(self.root, 2, rows=[row("A1"), row("N1")], corrections=[imputation("A1")])
        edit_increment(second, status="withdrawn")
        write_correction(self.root, 3, rows=[row("A2")], corrections=[imputation("A2")])
        self.refused("increment 0002: analysis_id 'N1' is already in the bundle", 3)

    def test_a_later_correction_never_frees_an_id_held_when_it_was_withdrawn(self) -> None:
        # 0001 replaced A2 without declaring it; 0002's published correction of A2 does not make A2 free.
        self.withdraw_first([row("A1"), row("A2")], [imputation("A1")])
        second = write_correction(self.root, 2, rows=[row("A2")], corrections=[imputation("A2")])
        accept(second)
        b = self.load()
        published_reserved_stage(self.root, 2, increment._fold(b, increment.get(b, 2), frozenset({"A2"})))
        write_correction(self.root, 3, rows=[row("A3")], corrections=[imputation("A3")])
        self.refused("increment 0001: analysis_id 'A2' is already in the bundle", 3)


class TestStudyCountN(CorrectionTestCase):
    """OGS-00011's study-count case: the ID is kept and its N excluded with its independently reviewed reason."""

    def setUp(self) -> None:
        super().setUp()
        # The bundle as regenerated from the reviewed inputs #618 already has: A3's and A4's fraction exclusions.
        fractions = {"A3": FRACTION_REASON, "A4": FRACTION_REASON}
        self.reviewed_then = write_reviewed_input(self.scratch / "then.tsv", fractions)
        self.reviewed = write_reviewed_input(self.scratch / "now.tsv", {**fractions, "A2": STUDY_COUNT_REASON})
        rows = [regenerated(r["analysis_id"], self.reviewed_then, excluded=code_of(r))
                for r in [*BASE_ROWS, row("A4")]]
        self.columns = regenerated_columns(rows)
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, rows=rows, columns=self.columns)

    def corrected(self, analysis_id: str = "A2", **changes: str) -> dict[str, str]:
        return {**regenerated(analysis_id, self.reviewed), **changes}

    def test_the_replacement_carries_its_reviewed_reason_and_the_fraction_exclusion_stands(self) -> None:
        self.assertIn(REASON_COLUMN, self.columns)
        write_correction(self.root, rows=[self.corrected()], corrections=[study_count("A2")], columns=self.columns)
        folded = {r["analysis_id"]: r for r in table(correction.rehearse(
            self.load(), 1, reviewed_sample_size_exclusions=self.reviewed)["analyses.tsv"])}
        self.assertEqual(folded["A2"][REASON_COLUMN], STUDY_COUNT_REASON)
        self.assertEqual(folded["A2"]["sample_size"], "1000")
        # Both existing fraction exclusions stand, apart from the study-count one and from the build exclusion.
        self.assertEqual(folded["A3"][REASON_COLUMN], FRACTION_REASON)
        self.assertEqual(folded["A4"][REASON_COLUMN], FRACTION_REASON)
        self.assertEqual({a: r["exclude_from_build"] for a, r in folded.items() if a != "X1"},
                         dict.fromkeys(("A1", "A2", "A3", "A4"), ""))
        self.assertEqual(folded["A1"][REASON_COLUMN], "")

    def test_only_reviewed_opt_outs_remain_active(self) -> None:
        write_correction(self.root, rows=[self.corrected()], corrections=[study_count("A2")], columns=self.columns)
        unreviewed = write_reviewed_input(self.scratch / "partial.tsv",
                                          {"A3": FRACTION_REASON, "A2": STUDY_COUNT_REASON})
        self.refused("active 'A4' carries a sample_size_column_exclusion_reason that is not reviewed",
                     reviewed_sample_size_exclusions=unreviewed)

    def test_the_declared_reason_is_the_reviewed_one_too(self) -> None:
        self.rewrite(rows=[self.corrected()], corrections=[study_count("A2", "A2: looked wrong")], columns=self.columns)
        self.refused("declares the reason 'A2: looked wrong', not its independently reviewed reason",
                     reviewed_sample_size_exclusions=self.reviewed)

    def test_the_reviewed_reason_is_found_by_the_generators_source_id(self) -> None:
        # The generator keys the reviewed table by `source_analysis_id`; a blank one falls back to the public id.
        shutil.rmtree(self.root)
        rows = [regenerated(r["analysis_id"], self.reviewed_then, excluded=code_of(r)) for r in [*BASE_ROWS, row("A4")]]
        rows[1]["source_analysis_id"] = "SOURCE-2"
        self.root = write_hybrid_bundle(self.registry, rows=rows, columns=self.columns)
        by_source = write_reviewed_input(self.scratch / "by-source.tsv", {**self.reviewed_then,
                                                                         "SOURCE-2": STUDY_COUNT_REASON})
        write_correction(self.root, rows=[self.corrected(source_analysis_id="SOURCE-2")],
                         corrections=[study_count("A2")], columns=self.columns)
        folded = {r["analysis_id"]: r for r in table(correction.rehearse(
            self.load(), 1, reviewed_sample_size_exclusions=by_source)["analyses.tsv"])}
        self.assertEqual(folded["A2"][REASON_COLUMN], STUDY_COUNT_REASON)
        self.assertEqual(folded["A4"][REASON_COLUMN], FRACTION_REASON)
        self.refused("'SOURCE-2' has no independently reviewed sample-size-column exclusion",
                     reviewed_sample_size_exclusions=self.reviewed)

    def test_a_fraction_reason_is_never_replaced_by_a_study_count_one(self) -> None:
        revised = write_reviewed_input(self.scratch / "revised.tsv", {"A3": STUDY_COUNT_REASON, "A4": FRACTION_REASON})
        self.rewrite(rows=[self.corrected("A3", **{REASON_COLUMN: STUDY_COUNT_REASON})],
                     corrections=[study_count("A3")], columns=self.columns)
        self.refused(f"would replace its existing {REASON_COLUMN} {FRACTION_REASON!r}",
                     reviewed_sample_size_exclusions=revised)

    def test_a_line_separator_in_the_reviewed_reason_folds_intact(self) -> None:
        pasted = "n column holds study counts\u2028reviewed 17 December"
        reviewed = write_reviewed_input(self.scratch / "pasted.tsv", {**self.reviewed_then, "A2": pasted})
        self.assertEqual(reviewed["A2"], pasted)
        write_correction(self.root, rows=[self.corrected(**{REASON_COLUMN: pasted})],
                         corrections=[study_count("A2", pasted)], columns=self.columns)
        folded = {r["analysis_id"]: r for r in table(correction.rehearse(
            self.load(), 1, reviewed_sample_size_exclusions=reviewed)["analyses.tsv"])}
        self.assertEqual(sorted(folded), ["A1", "A2", "A3", "A4", "X1"])
        self.assertEqual(folded["A2"][REASON_COLUMN], pasted)

    def test_the_reason_must_be_the_independently_reviewed_one(self) -> None:
        self.rewrite(rows=[self.corrected(**{REASON_COLUMN: "sample size looks wrong"})],
                     corrections=[study_count("A2")], columns=self.columns)
        self.refused("'A2' has no independently reviewed sample-size-column exclusion")
        self.refused("is not its independently reviewed reason", reviewed_sample_size_exclusions=self.reviewed)

    def test_study_count_n_that_remains_or_a_headline_change_is_refused(self) -> None:
        self.rewrite(rows=[self.corrected(**{REASON_COLUMN: ""})], corrections=[study_count("A2")],
                     columns=self.columns)
        self.refused("study-count N remains", reviewed_sample_size_exclusions=self.reviewed)
        self.rewrite(rows=[self.corrected(sample_size="52")], corrections=[study_count("A2")], columns=self.columns)
        self.refused("keeps the headline sample size", reviewed_sample_size_exclusions=self.reviewed)

    def test_an_imputation_correction_leaves_the_fraction_exclusion_as_it_is(self) -> None:
        self.rewrite(rows=[regenerated("A3", self.reviewed_then)], corrections=[imputation("A3")],
                     columns=self.columns)
        folded = {r["analysis_id"]: r for r in table(correction.rehearse(self.load(), 1)["analyses.tsv"])}
        self.assertEqual(folded["A3"][REASON_COLUMN], FRACTION_REASON)
        self.rewrite(rows=[regenerated("A3", {})], corrections=[imputation("A3")], columns=self.columns)
        self.refused(f"changes {REASON_COLUMN}, which no correction outcome changes")
        self.rewrite(rows=[self.corrected()], corrections=[imputation("A2")], columns=self.columns)
        self.refused(f"changes {REASON_COLUMN}, which no correction outcome changes",
                     reviewed_sample_size_exclusions=self.reviewed)

    def test_a_bundle_without_the_column_is_regenerated_from_its_reviewed_inputs(self) -> None:
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, rows=BASE_ROWS, columns=COLUMNS)
        self.rewrite(rows=[row("A2")], corrections=[study_count("A2")], columns=COLUMNS)
        message = self.refused(f"has no {REASON_COLUMN} column", reviewed_sample_size_exclusions=self.reviewed)
        self.assertIn("regenerate the bundle from its reviewed inputs", message)


# -- #626's physical review: the engine's map, identities and lineage (correction_review) -----------------


def _fp(tag: str, n: int = 10) -> dict[str, Any]:
    return {"algorithm": "opengwasdb-release-fingerprint-v1", "n_files": n, "sha256": (tag * 64)[:64]}


def _info(release_id: str, ids: list[str], tag: str, *, store_id: str = "OGS-00042", source: str | None = None,
          lineage: list[dict[str, Any]] | None = None, digest: str | None = None,
          completion_state: str = "reference_completed", excluded: list[dict[str, str]] | None = None,
          stored_n: list[str] = ()) -> dict[str, Any]:
    """What `opengwasdb info --format json --fingerprint --analysis-map [--content-digest]` prints (v0.40.0)."""
    provenance: dict[str, Any] = {
        "sample_size": {"analyses": [{"analysis_id": a, "column": "n"} for a in stored_n], "excluded": excluded or []},
        "sample_size_repair": {"flagged": []},
    }
    if source is not None:
        provenance["source_release_id"] = source
    if lineage is not None:
        provenance["lineage"] = lineage
    info = {"store_id": store_id, "release_id": release_id, "format_version": "0.4.0",
            "completion_state": completion_state, "n_analyses": len(ids), "fingerprint": _fp(tag),
            "analysis_map": [{"analysis_id": a, "analysis_index": i} for i, a in enumerate(ids)],
            "provenance": provenance}
    if digest is not None:
        info["content_digest"] = {"algorithm": "opengwasdb-store-content-sha256-v1", "sha256": digest * 64}
    return info


def _splice_entry(source: str, source_tag: str, increment: str, increment_tag: str, drops: list[str],
                  added: list[str], after: int) -> dict[str, Any]:
    return {"tool": "opengwasdb splice-release", "source_release_id": source, "source_fingerprint": _fp(source_tag),
            "increment_release_id": increment, "increment_fingerprint": _fp(increment_tag),
            "dropped": list(drops), "added": list(added), "n_analyses_after": after}


class TestThePhysicalReview(unittest.TestCase):
    """The engine's Analysis map, checked against expectations it did not produce (#596's map review, #626)."""

    PARENT = ["A1", "A2", "A3", "A4", "A5"]

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        self.live, self.mid, self.inc1, self.out1, self.inc2, self.staged = (
            self.dir / n for n in ("live", "mid", "inc1", "out1", "inc2", "staged"))
        self.answers: dict[Path, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        # Link 0 replaces A2 and A4; link 1 replaces A1.
        out1 = ["A1", "A3", "A5", "A2", "A4"]
        cand = ["A3", "A5", "A2", "A4", "A1"]
        self.answers = {
            self.live: _info("P", self.PARENT, "1", completion_state="observed_only"),
            self.mid: _info("P-completed", self.PARENT, "2", source="P"),
            self.inc1: _info("I1", ["A2", "A4"], "3"),
            self.out1: _info("O1", out1, "4", source="P",
                             lineage=[_splice_entry("P-completed", "2", "I1", "3", ["A2", "A4"], ["A2", "A4"], 5)]),
            self.inc2: _info("I2", ["A1"], "5"),
            self.staged: _info("C", cand, "6", source="P", digest="d", lineage=[
                _splice_entry("P-completed", "2", "I1", "3", ["A2", "A4"], ["A2", "A4"], 5),
                _splice_entry("O1", "4", "I2", "5", ["A1"], ["A1"], 5)]),
        }
        self.manifest1 = self.write("m1.tsv", "analysis_id\tanalysis_index\tsample_size\nA4\t1\t9\nA2\t0\t9\n")
        self.manifest2 = self.write("m2.tsv", "analysis_id\tanalysis_index\nA1\t0\n")
        self.drops1 = self.write("d1.txt", "A2,A4\n")
        self.drops2 = self.write("d2.txt", "A1\n")
        self.acceptance = self.dir / "acceptance.yaml"
        self.document = self.accepted()
        self.save()

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text)
        return path

    def sha(self, path: Path) -> str:
        import hashlib
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def release(self, path: Path | None = None, *, of: Path) -> dict[str, Any]:
        info = self.answers[of]
        return {**({"path": str(path)} if path else {}), "release_id": info["release_id"], "fingerprint": info["fingerprint"]}

    def splice_report(self, name: str, *, release: str, source: str, source_tag: str, increment: str,
                      drops: list[str], added: list[str], kept: int, **changes: Any) -> Path:
        """What `opengwasdb splice-release` prints (v0.40.0): the plan, the proof and validate's verdict."""
        import json
        report = {"release_id": release, "source_release_id": source, "source_fingerprint": _fp(source_tag),
                  "increment_release_id": increment, "dropped": list(drops), "added": list(added),
                  "proof": {"kept_analyses": kept, "added_analyses": len(added), "refused_ids": [],
                            "answer_proof": {"differences": 0, "added": {"differences": 0}}},
                  "validate": {"errors": [], "findings": []}}
        report.update(changes)
        return self.write(name, json.dumps(report))

    def file(self, path: Path) -> dict[str, str]:
        return {"path": str(path), "sha256": self.sha(path)}

    def accepted(self) -> dict[str, Any]:
        proof = self.write("splice.out", "{}")
        self.report1 = self.splice_report("splice1.json", release="O1", source="P-completed", source_tag="2",
                                          increment="I1", drops=["A2", "A4"], added=["A2", "A4"], kept=3)
        self.report2 = self.splice_report("splice2.json", release="C", source="O1", source_tag="4",
                                          increment="I2", drops=["A1"], added=["A1"], kept=4)
        return {
            "schema": correction_review.ACCEPTANCE_SCHEMA, "store_id": "OGS-00042", "reason": "reviewed",
            "approved": {"by": "owner", "at": "2026-12-24", "where": "https://example.invalid/619"},
            "registered": self.release(of=self.live),
            "parent": self.release(of=self.live),
            "intermediate": self.release(self.mid, of=self.mid),
            "links": [
                {"source": self.release(self.mid, of=self.mid), "increment": self.release(self.inc1, of=self.inc1),
                 "manifest": {"path": str(self.manifest1), "sha256": self.sha(self.manifest1)},
                 "drops": {"path": str(self.drops1), "sha256": self.sha(self.drops1)},
                 "output": self.release(self.out1, of=self.out1), "report": self.file(self.report1)},
                {"source": self.release(self.out1, of=self.out1), "increment": self.release(self.inc2, of=self.inc2),
                 "manifest": {"path": str(self.manifest2), "sha256": self.sha(self.manifest2)},
                 "drops": {"path": str(self.drops2), "sha256": self.sha(self.drops2)},
                 "output": self.release(of=self.staged), "report": self.file(self.report2)},
            ],
            "candidate": {**self.release(of=self.staged), "content_digest": self.answers[self.staged]["content_digest"]},
            "proof": [{"path": str(proof), "sha256": self.sha(proof)}],
            "accepted_warnings": ["w"], "accepted_skips": ["completion.recorded_total"], "erratum": "e",
        }

    def save(self) -> None:
        import yaml
        self.acceptance.write_text(yaml.safe_dump(self.document, sort_keys=False))

    def runner(self, argv: Any) -> subprocess.CompletedProcess[str]:
        import json
        argv = list(argv)
        self.calls.append(argv)
        self.assertEqual(argv[:2], ["opengwasdb", "info"])
        self.assertIn("--analysis-map", argv)
        self.assertIn("--fingerprint", argv)
        info = dict(self.answers[Path(argv[2])])
        if "--content-digest" not in argv:
            info.pop("content_digest", None)
        return subprocess.CompletedProcess(argv, 0, json.dumps(info), "")

    def review(self) -> correction_review.Review:
        return correction_review.review(correction_review.load_acceptance(self.acceptance), live=self.live,
                                        staged=self.staged, runner=self.runner)

    def refused(self, fragment: str) -> str:
        with self.assertRaises(correction_review.CorrectionReviewRefused) as caught:
            self.review()
        self.assertIn(fragment, str(caught.exception))
        return str(caught.exception)

    def test_an_accepted_chain_passes_and_binds_the_candidate_digest(self) -> None:
        reviewed = self.review()
        self.assertEqual(reviewed.map, ["A3", "A5", "A2", "A4", "A1"])
        self.assertEqual(reviewed.identity["content_digest"]["sha256"], "d" * 64)
        digests = [c for c in self.calls if "--content-digest" in c]
        self.assertEqual([c[2] for c in digests], [str(self.staged)], "only the candidate is digested, once")
        self.assertEqual(len(self.calls), len(set(c[2] for c in self.calls)), "each release is read once")

    def test_a_truncated_candidate_map_is_refused_even_when_its_own_count_agrees(self) -> None:
        cut = _info("C", ["A3", "A5", "A2", "A4"], "6", digest="d",
                    lineage=self.answers[self.staged]["provenance"]["lineage"])
        cut["provenance"]["lineage"][-1] = {**cut["provenance"]["lineage"][-1]}
        self.answers[self.staged] = cut
        self.refused("is not the one expected: it holds 4 Analyses, not the 5 expected; missing ['A1']")

    def test_a_permuted_candidate_is_refused_by_index(self) -> None:
        self.answers[self.staged]["analysis_map"] = [
            {"analysis_id": a, "analysis_index": i} for i, a in enumerate(["A5", "A3", "A2", "A4", "A1"])]
        self.refused("first index differences 0: 'A5' not 'A3'")

    def test_a_dropped_id_kept_in_place_of_its_replacement_is_refused(self) -> None:
        self.answers[self.staged]["analysis_map"] = [
            {"analysis_id": a, "analysis_index": i} for i, a in enumerate(["A1", "A3", "A5", "A2", "A4"])]
        self.refused("is not the one expected")

    def test_the_increment_map_is_held_to_its_manifest(self) -> None:
        self.answers[self.inc1]["analysis_map"] = [
            {"analysis_id": a, "analysis_index": i} for i, a in enumerate(["A4", "A2"])]
        self.refused("link 0 Increment's Analysis map is not the one expected")

    def test_the_intermediate_keeps_the_parent_axis_and_completes_the_parent(self) -> None:
        self.answers[self.mid]["analysis_map"].reverse()
        for i, entry in enumerate(self.answers[self.mid]["analysis_map"]):
            entry["analysis_index"] = i
        self.refused("the intermediate's Analysis map is not the one expected")
        self.setUp()
        self.answers[self.mid]["provenance"]["source_release_id"] = "OTHER"
        self.refused("the intermediate completes 'OTHER', not the live Store 'P'")

    def test_another_live_store_digest_or_fingerprint_is_refused(self) -> None:
        self.answers[self.live]["release_id"] = "P2"
        self.refused("the live Store is release 'P2', not the accepted 'P'")
        self.setUp()
        self.answers[self.staged]["content_digest"]["sha256"] = "e" * 64
        self.refused("the candidate's content digest is")
        self.setUp()
        self.answers[self.out1]["fingerprint"] = _fp("9")
        self.refused("the link 0 output's fingerprint is")

    def test_links_must_join_where_the_last_one_ended(self) -> None:
        self.document["links"][1]["source"] = self.release(self.mid, of=self.mid)
        self.save()
        self.refused("link 1 starts from 'P-completed', not where the last ended ('O1')")

    def test_the_engine_lineage_must_record_the_accepted_link(self) -> None:
        self.answers[self.staged]["provenance"]["lineage"][-1]["dropped"] = ["A3"]
        self.refused("the candidate's last lineage entry drops other ids than the accepted drop list")

    def test_an_input_file_that_is_not_the_accepted_one_is_refused(self) -> None:
        self.manifest1.write_text("analysis_id\tanalysis_index\nA2\t0\nA4\t1\n")
        self.refused("is not the file accepted")

    def test_expected_map_refuses_an_unknown_drop_and_an_undeclared_replace(self) -> None:
        with self.assertRaisesRegex(correction_review.CorrectionReviewRefused, "which the source does not hold"):
            correction_review.expected_map(["A1", "A2"], ["Z"], [])
        with self.assertRaisesRegex(correction_review.CorrectionReviewRefused, "a replace is a drop and an add"):
            correction_review.expected_map(["A1", "A2"], [], ["A1"])

    def test_a_map_out_of_order_or_naming_an_id_twice_is_no_map(self) -> None:
        with self.assertRaisesRegex(correction_review.CorrectionReviewRefused, "not .analysis_id, analysis_index: 0"):
            correction_review.map_ids({"analysis_map": [{"analysis_id": "A", "analysis_index": 1}]}, "x")
        twice = {"analysis_map": [{"analysis_id": "A", "analysis_index": 0}, {"analysis_id": "A", "analysis_index": 1}]}
        with self.assertRaisesRegex(correction_review.CorrectionReviewRefused, "more than once"):
            correction_review.map_ids(twice, "x")
        with self.assertRaisesRegex(correction_review.CorrectionReviewRefused, "gives no Analysis map"):
            correction_review.map_ids({}, "x")

    def test_the_acceptance_record_is_read_strictly(self) -> None:
        self.document["surprise"] = 1
        self.save()
        with self.assertRaisesRegex(correction_review.CorrectionReviewRefused, r"unknown keys \['surprise'\]"):
            correction_review.load_acceptance(self.acceptance)

    def test_store_info_asks_the_engine_for_the_map_in_the_same_call(self) -> None:
        from ogstores.store_info import store_info
        seen: list[list[str]] = []

        def runner(argv: Any) -> subprocess.CompletedProcess[str]:
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        store_info("/s", runner, fingerprint=True, content_digest=True, analysis_map=True)
        self.assertEqual(seen, [["opengwasdb", "info", "/s", "--format", "json", "--fingerprint",
                                 "--content-digest", "--analysis-map"]])

    def test_validation_warnings_are_accepted_only_by_their_exact_message(self) -> None:
        carried, refused = correction_review.judge_findings(
            [{"severity": "warning", "rule": "r", "message": "w"}, {"severity": "warning", "rule": "r", "message": "w"},
             {"severity": "skip", "rule": "s", "message": "x"}], ["w"], ["s"])
        self.assertEqual((carried, refused), (["w"], ["r: w"]))

    def test_a_skipped_check_is_accepted_only_by_its_rule(self) -> None:
        findings = [{"severity": "skip", "rule": "completion.recorded_total", "message": "not run"},
                    {"severity": "skip", "rule": "maps.ld", "message": "not run"}]
        self.assertEqual(correction_review.judge_findings(findings, [], ["completion.recorded_total"]),
                         ([], ["maps.ld (skipped): not run"]))
        self.assertEqual(len(correction_review.judge_findings(findings, [])[1]), 2)


    # -- a correction keeps public membership: same-ID links only (ADR 0045, 17 Dec 2026; #619 review) --------

    def replace_a1_with(self, new_id: str) -> None:
        """Link 1 drops A1 and adds `new_id`, with every map, lineage entry and report agreeing."""
        cand = ["A3", "A5", "A2", "A4", new_id]
        self.answers[self.inc2] = _info("I2", [new_id], "5")
        self.answers[self.staged] = _info("C", cand, "6", source="P", digest="d", lineage=[
            _splice_entry("P-completed", "2", "I1", "3", ["A2", "A4"], ["A2", "A4"], 5),
            _splice_entry("O1", "4", "I2", "5", ["A1"], [new_id], 5)])
        self.manifest2.write_text(f"analysis_id\tanalysis_index\n{new_id}\t0\n")
        self.report2 = self.splice_report("splice2.json", release="C", source="O1", source_tag="4",
                                          increment="I2", drops=["A1"], added=[new_id], kept=4)
        self.document["links"][1]["manifest"] = self.file(self.manifest2)
        self.document["links"][1]["report"] = self.file(self.report2)
        self.save()

    def test_a_link_that_drops_one_id_and_adds_another_is_refused(self) -> None:
        self.replace_a1_with("B1")
        message = self.refused("link 1 drops ['A1'] and adds ['B1']")
        self.assertIn("under their own ids only", message)

    def test_a_same_id_replacement_is_still_accepted(self) -> None:
        self.replace_a1_with("A1")
        self.assertEqual(self.review().map, ["A3", "A5", "A2", "A4", "A1"])

    # -- every link's full engine proof, bound to the link, its scope checked (#619 review) ---------------

    def set_report(self, link: int, path: Path) -> None:
        self.document["links"][link]["report"] = self.file(path)
        self.save()

    def test_a_link_needs_its_own_splice_report(self) -> None:
        del self.document["links"][0]["report"]
        self.save()
        with self.assertRaisesRegex(correction_review.CorrectionReviewRefused, r"missing keys \['report'\]"):
            correction_review.load_acceptance(self.acceptance)

    def test_a_report_of_another_splice_is_refused(self) -> None:
        self.set_report(0, self.report2)
        self.refused("link 0's splice report records release_id 'C', not 'O1'")
        self.setUp()
        other = self.splice_report("other.json", release="O1", source="P-completed", source_tag="9", increment="I1",
                                   drops=["A2", "A4"], added=["A2", "A4"], kept=3)
        self.set_report(0, other)
        self.refused("link 0's splice report records source_fingerprint")
        self.setUp()
        other = self.splice_report("other.json", release="O1", source="P-completed", source_tag="2", increment="I1",
                                   drops=["A2"], added=["A2", "A4"], kept=3)
        self.set_report(0, other)
        self.refused("link 0's splice report drops other ids than the accepted drop list")

    def test_a_deferred_proof_is_refused_without_completed_prove_only_evidence(self) -> None:
        deferred = self.splice_report("deferred.json", release="C", source="O1", source_tag="4", increment="I2",
                                      drops=["A1"], added=["A1"], kept=4, proof="deferred", validate="deferred")
        self.set_report(1, deferred)
        self.refused("link 1's proof is deferred, and no completed --prove-only report binds it")

    def test_a_deferred_proof_completed_by_prove_only_is_accepted(self) -> None:
        deferred = self.splice_report("deferred.json", release="C", source="O1", source_tag="4", increment="I2",
                                      drops=["A1"], added=["A1"], kept=4, proof="deferred", validate="deferred")
        proved = self.splice_report("proved.json", release="C", source="O1", source_tag="4", increment="I2",
                                    drops=["A1"], added=["A1"], kept=4)
        self.document["links"][1]["report"] = self.file(deferred)
        self.document["links"][1]["prove_only"] = self.file(proved)
        self.save()
        self.review()

    def test_a_lineage_entry_that_records_a_deferred_proof_needs_prove_only_evidence(self) -> None:
        self.answers[self.staged]["provenance"]["lineage"][-1]["proof"] = "deferred"
        self.refused("link 1's proof is deferred, and no completed --prove-only report binds it")

    def test_a_prove_only_report_of_another_release_does_not_complete_the_proof(self) -> None:
        deferred = self.splice_report("deferred.json", release="C", source="O1", source_tag="4", increment="I2",
                                      drops=["A1"], added=["A1"], kept=4, proof="deferred", validate="deferred")
        proved = self.splice_report("proved.json", release="O1", source="O1", source_tag="4", increment="I2",
                                    drops=["A1"], added=["A1"], kept=4)
        self.document["links"][1]["report"] = self.file(deferred)
        self.document["links"][1]["prove_only"] = self.file(proved)
        self.save()
        self.refused("link 1's --prove-only report records release_id 'O1', not 'C'")

    def test_the_proof_scope_must_cover_every_kept_and_added_analysis(self) -> None:
        narrow = self.splice_report("narrow.json", release="O1", source="P-completed", source_tag="2", increment="I1",
                                    drops=["A2", "A4"], added=["A2", "A4"], kept=2)
        self.set_report(0, narrow)
        self.refused("link 0's splice report's proof covers 2 kept Analyses, not the 3 the link keeps")
        self.setUp()
        narrow = self.splice_report("narrow.json", release="O1", source="P-completed", source_tag="2", increment="I1",
                                    drops=["A2", "A4"], added=["A2", "A4"], kept=3)
        import json
        report = json.loads(narrow.read_text())
        report["proof"]["added_analyses"] = 1
        narrow.write_text(json.dumps(report))
        self.set_report(0, narrow)
        self.refused("link 0's splice report's proof covers 1 added Analyses, not the 2 the link adds")

    def test_a_proof_with_differences_refusals_or_validate_errors_is_refused(self) -> None:
        import json
        for change, fragment in (
            (lambda r: r["proof"]["answer_proof"].update(differences=1), "answer proof found 1 difference"),
            (lambda r: r["proof"]["answer_proof"]["added"].update(differences=2), "answer proof found 2 difference"),
            (lambda r: r["proof"].update(refused_ids=["A3"]), "refused ['A3']"),
            (lambda r: r["validate"].update(errors=[{"rule": "x"}]), "validate reports 1 error"),
            (lambda r: r.update(proof={}), "no full proof"),
        ):
            self.setUp()
            report = json.loads(self.report1.read_text())
            change(report)
            self.report1.write_text(json.dumps(report))
            self.set_report(0, self.report1)
            self.refused(fragment)

    def test_the_acceptance_record_keeps_each_link_report_by_value(self) -> None:
        record = correction_review.load_acceptance(self.acceptance).record()
        self.assertEqual(record["links"][0]["report"], self.file(self.report1))
        self.assertNotIn("prove_only", record["links"][0])
        self.assertEqual(record["registered"]["release_id"], "P")


class TestTheBundleAgreesWithThePhysicalRelease(CorrectionTestCase):
    """The Release Bundle describes the physical candidate by id, with any unrecorded opt-out named (#619 ruling)."""

    PLACEHOLDER = "n column is 1 on every row, a placeholder, not a sample size"

    def setUp(self) -> None:
        super().setUp()
        self.reviewed = {"A2": STUDY_COUNT_REASON, "A3": self.PLACEHOLDER}
        shutil.rmtree(self.root)
        rows = [regenerated("A1", self.reviewed), regenerated("A2", self.reviewed),
                regenerated("X1", self.reviewed, excluded="no_build_eligible_rows"),
                regenerated("A3", self.reviewed)]
        self.root = write_hybrid_bundle(self.registry, rows=rows, columns=regenerated_columns(rows))
        self.sizes = {r["analysis_id"]: r["sample_size"] for r in rows}
        self.physical = {r["analysis_id"]: dict(r) for r in rows if r["analysis_id"] != "X1"}
        self.candidate = _info("C", ["A1", "A2", "A3"], "6",
                               excluded=[{"analysis_id": "A2", "reason": STUDY_COUNT_REASON}])
        self.deviation = correction_review.UnrecordedExclusion("A3", self.sizes["A3"], self.PLACEHOLDER)

    def agreement(self, **options: Any) -> tuple[list[str], list[str]]:
        options.setdefault("physical_rows", self.physical)
        found = correction_review.bundle_agreement(self.load(), self.candidate, **options)
        self.notes = found.notes
        return found.errors, found.deviations

    def test_an_unrecorded_reviewed_opt_out_is_refused_unless_accepted(self) -> None:
        errors, deviations = self.agreement()
        self.assertEqual(deviations, [])
        self.assertTrue(any(e.startswith("A3's opt-out of per-variant N is") for e in errors), errors)

    def test_an_accepted_unrecorded_opt_out_is_a_named_deviation_not_a_silent_pass(self) -> None:
        errors, deviations = self.agreement(unrecorded=[self.deviation])
        self.assertEqual(errors, [])
        self.assertEqual(len(deviations), 1)
        self.assertIn("A3: the reviewed opt-out of per-variant N", deviations[0])
        self.assertIn("is not recorded in this release", deviations[0])
        self.assertIn("The next correction of the Store that touches it records it", deviations[0])

    def test_it_is_refused_when_the_release_stores_n_for_the_analysis(self) -> None:
        self.candidate["provenance"]["sample_size"]["analyses"] = [{"analysis_id": "A3", "column": "n"}]
        errors, deviations = self.agreement(unrecorded=[self.deviation])
        self.assertEqual(deviations, [])
        self.assertIn("A3 is accepted as an unrecorded opt-out of per-variant N, but the release stores per-variant "
                      "N for it", errors)
        self.candidate["provenance"]["sample_size"]["analyses"] = []
        self.candidate["provenance"]["sample_size_repair"]["flagged"] = ["A3"]
        self.assertIn("stores per-variant N", " ".join(self.agreement(unrecorded=[self.deviation])[0]))

    def test_it_is_refused_when_the_physical_sample_size_differs(self) -> None:
        self.physical["A3"]["sample_size"] = "1"
        errors, deviations = self.agreement(unrecorded=[self.deviation])
        self.assertEqual(deviations, [])
        self.assertIn(f"the release's own row has sample_size '1', not the reviewed {self.sizes['A3']}", " ".join(errors))
        self.physical["A3"]["sample_size"] = self.sizes["A3"]
        errors, _ = self.agreement(unrecorded=[correction_review.UnrecordedExclusion("A3", "7", self.PLACEHOLDER)])
        self.assertIn("analyses.tsv's sample_size is", " ".join(errors))

    def test_it_is_refused_when_the_release_records_it_after_all(self) -> None:
        self.candidate["provenance"]["sample_size"]["excluded"].append({"analysis_id": "A3", "reason": self.PLACEHOLDER})
        errors, _ = self.agreement(unrecorded=[self.deviation])
        self.assertIn("it is no deviation", " ".join(errors))

    def test_active_rows_and_physical_analyses_agree_by_id(self) -> None:
        self.candidate["analysis_map"].append({"analysis_id": "Z9", "analysis_index": 3})
        errors, _ = self.agreement(unrecorded=[self.deviation])
        self.assertIn("1 physical Analyses have no active row in analyses.tsv: ['Z9']", errors)

    def test_a_copied_column_that_is_not_the_releases_is_refused(self) -> None:
        self.physical["A1"]["n_cases"] = "17"
        errors, _ = self.agreement(unrecorded=[self.deviation])
        self.assertTrue(any(e.startswith("1 Analyses' n_cases in analyses.tsv is not the release's") for e in errors),
                        errors)

    def test_the_scope_the_release_decided_is_reported_not_refused(self) -> None:
        self.physical["A1"]["sample_size_scope"] = "variant_level"
        errors, _ = self.agreement(unrecorded=[self.deviation])
        self.assertEqual(errors, [])
        self.assertEqual(self.notes, ["1 Analyses are variant_level in the release and analysis_level in "
                                      "analyses.tsv: the release decides sample_size_scope, and the Analysis "
                                      "Catalog takes the release's (#618)"])

    def test_a_sidecar_out_of_step_with_analyses_tsv_is_refused_by_the_contract(self) -> None:
        sidecar = self.root / "sidecars" / "quality_checks.tsv"
        self.assertTrue(sidecar.is_file(), "the fixture bundle carries a Quality Check sidecar")
        lines = sidecar.read_text().splitlines(keepends=True)
        sidecar.write_text("".join(lines[:-1]))
        errors, _ = self.agreement(unrecorded=[self.deviation])
        self.assertTrue(any(e.startswith("bundle-check: ") for e in errors), errors)

    def test_a_bundle_without_the_column_is_regenerated(self) -> None:
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, rows=BASE_ROWS)
        errors = correction_review.bundle_errors(self.load(), self.candidate)
        self.assertIn("regenerate the bundle from its reviewed inputs", " ".join(errors))

    def test_a_bundle_without_the_column_stands_where_nothing_records_an_opt_out(self) -> None:
        # OGS-00009's published bundle predates the column, and neither its release nor an acceptance records an
        # opt-out: the absent column says the same as an empty one, and nothing is added to the bundle.
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, rows=BASE_ROWS)
        before = (self.root / "analyses.tsv").read_bytes()
        none_recorded = _info("C", ["A1", "A2", "A3"], "6")
        found = correction_review.bundle_agreement(self.load(), none_recorded)
        self.assertEqual(found.errors, [])
        self.assertTrue(any(REASON_COLUMN in note for note in found.notes), found.notes)
        self.assertEqual((self.root / "analyses.tsv").read_bytes(), before)
        with self.subTest("an opt-out the acceptance names still needs the column"):
            errors = correction_review.bundle_agreement(self.load(), none_recorded, unrecorded=[self.deviation]).errors
            self.assertIn("regenerate the bundle from its reviewed inputs", " ".join(errors))
        with self.subTest("any other absent column is still refused"):
            shutil.rmtree(self.root)
            self.root = write_hybrid_bundle(self.registry, rows=[{k: v for k, v in r.items() if k != "sample_size"}
                                                                 for r in BASE_ROWS])
            self.assertNotEqual(correction_review.bundle_errors(self.load(), none_recorded), [])


class TestTheLiveParentIsBoundToTheRegistry(unittest.TestCase):
    """The live parent is the registered release, or its in-place descendant, named; bound by full fingerprint.

    #619: OGS-00011's 13 Dec repair. The registry's record names its release by id only, so the
    acceptance names the registered release's fingerprint, and the engine lineage must carry it exactly.
    """

    REGISTERED = correction_review.Release("OGS-00042", _fp("8"))

    def repair(self, **changes: Any) -> dict[str, Any]:
        return {"tool": "opengwasdb repair-sample-sizes", "reason": "per-variant N written into 955 Analyses",
                "source_release_id": "OGS-00042", "source_fingerprint": _fp("8"), "added": [], "dropped": [],
                "n_analyses_before": 5, "n_analyses_after": 5, "at": "2026-12-13T14:32:25Z", **changes}

    def parent(self, *lineage: dict[str, Any]) -> dict[str, Any]:
        return {"release_id": "OGS-00042-n", "fingerprint": _fp("9"), "provenance": {"lineage": list(lineage)}}

    def bind(self, parent: dict[str, Any], registered: str | None = "OGS-00042",
             accepted: correction_review.Release | None = None) -> tuple[list[str], list[str]]:
        return correction_review.registered_parent(parent, registered, accepted or self.REGISTERED)

    def test_the_registered_release_itself_is_bound_by_its_fingerprint(self) -> None:
        self.assertEqual(self.bind({"release_id": "OGS-00042", "fingerprint": _fp("8")}), ([], []))
        errors, _ = self.bind({"release_id": "OGS-00042", "fingerprint": _fp("7")})
        self.assertIn("the live Store is the registered release 'OGS-00042', but its fingerprint", errors[0])

    def test_an_in_place_repair_of_the_registered_release_is_a_named_deviation(self) -> None:
        errors, deviations = self.bind(self.parent(self.repair()))
        self.assertEqual(errors, [])
        self.assertEqual(len(deviations), 1)
        self.assertIn("names OGS-00042, but the live Store is OGS-00042-n (10 files, fingerprint " + "9" * 64,
                      deviations[0])
        self.assertIn("by opengwasdb repair-sample-sizes ('per-variant N written into 955 Analyses'", deviations[0])
        self.assertIn("from OGS-00042 (10 files, fingerprint " + "8" * 64 + ")", deviations[0])

    def test_a_registered_release_whose_lineage_fingerprint_is_not_the_accepted_one_refuses(self) -> None:
        errors, deviations = self.bind(self.parent(self.repair(source_fingerprint=_fp("7"))))
        self.assertEqual(deviations, [])
        self.assertIn("records the registered release OGS-00042 with fingerprint", errors[0])
        self.assertIn("not the accepted", errors[0])

    def test_the_accepted_registered_release_must_be_the_one_the_registry_names(self) -> None:
        errors, _ = self.bind(self.parent(self.repair()), accepted=correction_review.Release("OGS-00041", _fp("8")))
        self.assertIn("the acceptance record binds registered release 'OGS-00041', but the registry's record names "
                      "'OGS-00042'", errors[0])

    def test_a_step_that_changed_analyses_refuses(self) -> None:
        errors, _ = self.bind(self.parent(self.repair(dropped=["A1"])))
        self.assertIn("which changed its Analyses", errors[0])
        errors, _ = self.bind(self.parent(self.repair(n_analyses_before=4)))
        self.assertIn("which changed its Analyses", errors[0])

    def test_a_lineage_that_does_not_reach_the_registered_release_refuses(self) -> None:
        errors, _ = self.bind(self.parent(self.repair(source_release_id="OTHER")))
        self.assertIn("does not reach it", errors[0])
        errors, _ = self.bind(self.parent())
        self.assertIn("does not reach it", errors[0])
        errors, _ = self.bind(self.parent(self.repair()), None)
        self.assertIn("names no published release", errors[0])


class TestTheSealedStagedCopy(unittest.TestCase):
    """A staged correction digested once, under its run lock, read-only and sealed (#619 review: no second digest)."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        self.staged = self.dir / "store.opengwasdb.correction"
        (self.staged / "dense").mkdir(parents=True)
        (self.staged / "manifest.json").write_text("{}")
        (self.staged / "dense" / "c.0").write_bytes(b"\x00" * 8)
        self.calls: list[list[str]] = []
        self.identity = {"release_id": "C", "fingerprint": _fp("6"),
                         "content_digest": {"algorithm": "opengwasdb-store-content-sha256-v1", "sha256": "d" * 64},
                         "correction": True}

    def runner(self, argv: Any) -> subprocess.CompletedProcess[str]:
        import json
        self.calls.append(list(argv))
        info = {"store_id": "OGS-00042", "release_id": "C", "fingerprint": _fp("6")}
        if "--content-digest" in argv:
            info["content_digest"] = self.identity["content_digest"]
        return subprocess.CompletedProcess(argv, 0, json.dumps(info), "")

    def test_a_seal_makes_files_read_only_and_survives_the_rename_into_place(self) -> None:
        from ogstores import release_identity
        sealed = release_identity.seal(self.staged)
        self.assertFalse((self.staged / "dense" / "c.0").stat().st_mode & 0o222)
        partial = self.dir / "store.opengwasdb.partial"
        self.staged.rename(partial)
        self.assertEqual(sealed.differences(partial), [])
        release_identity.verify_sealed(self.identity, partial, sealed, runner=self.runner)
        self.assertFalse(any("--content-digest" in c for c in self.calls), "no second digest")
        release_identity.unseal(partial, sealed)
        self.assertTrue((partial / "dense" / "c.0").stat().st_mode & 0o200)

    def test_unsealing_gives_back_only_the_bits_the_seal_took(self) -> None:
        import os
        from ogstores import release_identity
        os.chmod(self.staged / "manifest.json", 0o440)
        sealed = release_identity.seal(self.staged)
        self.assertEqual(set(sealed.taken), {"dense/c.0"}, "the file already read-only was not taken from")
        spec = sealed.marker_spec()
        self.assertEqual({name: spec["except"].get(name, spec["write_bits"]) for name in ("dense/c.0", "manifest.json")},
                         {"dense/c.0": sealed.taken["dense/c.0"], "manifest.json": 0})
        for given in (sealed, spec):
            with self.subTest(given=type(given).__name__):
                release_identity.unseal(self.staged, given)
                self.assertEqual((self.staged / "manifest.json").stat().st_mode & 0o777, 0o440)
                self.assertTrue((self.staged / "dense" / "c.0").stat().st_mode & 0o200)
                release_identity.seal(self.staged)

    def test_a_write_to_the_staged_copy_after_review_still_refuses(self) -> None:
        import os
        from ogstores import release_identity
        sealed = release_identity.seal(self.staged)
        target = self.staged / "dense" / "c.0"
        os.chmod(target, 0o644)
        target.write_bytes(b"\x01" * 8)  # same size: the fingerprint cannot see it
        with self.assertRaisesRegex(release_identity.ReleaseIdentityError, r"changed after it was sealed"):
            release_identity.verify_sealed(self.identity, self.staged, sealed, runner=self.runner)

    def test_an_added_or_removed_entry_refuses(self) -> None:
        from ogstores import release_identity
        sealed = release_identity.seal(self.staged)
        (self.staged / "dense" / "extra").write_text("x")
        self.assertTrue(any("added ['dense/extra']" in d for d in sealed.differences(self.staged)))
        sealed = release_identity.seal(self.staged)
        (self.staged / "dense" / "extra").unlink()
        self.assertTrue(any("removed" in d for d in sealed.differences(self.staged)))

    def test_another_identity_refuses_even_with_the_seal_intact(self) -> None:
        from ogstores import release_identity
        sealed = release_identity.seal(self.staged)
        with self.assertRaisesRegex(release_identity.ReleaseIdentityError, "is not the Store the marker verified"):
            release_identity.verify_sealed({**self.identity, "release_id": "OTHER"}, self.staged, sealed,
                                           runner=self.runner)

    def test_operator_recovery_has_no_seal_and_digests_again(self) -> None:
        from ogstores import release_identity
        with mock.patch.object(release_identity, "_info", side_effect=lambda path, runner, **kw: {
                "store_id": "OGS-00042", "release_id": "C", "fingerprint": _fp("6")}), \
                mock.patch.object(release_identity, "store_digest", return_value=self.identity["content_digest"]) as digest:
            release_identity.verify_staged(self.identity, self.staged)
        digest.assert_called_once()


class TestACorrectionsObservedBlock(unittest.TestCase):
    """What a correction's Validation Record says the release holds is measured on the staged release (#643).

    Both producers, a completion and its splices and `rescale-effects`, publish through `_observed`. A
    completed Dense release's `provenance.n_variants` is its count before completion (OGS-00009's record
    said 9,846,080 for an axis of 20,931,948), so the count is the release's own variant axis.
    """

    def test_the_axis_and_post_step_facts_are_the_staged_release_s(self) -> None:
        import types

        import numpy as np
        from ogstores import paths, publish_correction
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        partial = paths.partial_store_path("OGS-00042", root=root)
        for directory in ("data.zarr/rho", "data.zarr/indexed_subsets/hm3", "data.zarr/top_hits/p_5e_08/clumps"):
            (partial / directory).mkdir(parents=True)
        np.save(partial / "variant_position.npy", np.arange(7, dtype="uint32"))
        (partial / "analyses.tsv").write_text(
            "analysis_id\tn_loci_5e8\tn_unclumped_5e8\nA1\t4\t2\nA2\t\t\nA3\t1\t0\n", encoding="utf-8")
        candidate = {"format_version": "0.4.0", "n_analyses": 3, "association_coverage": "gwas",
                     "reference_assembly": "GRCh38", "completion_state": "reference_completed",
                     "release_id": "OGS-00042-s-1", "provenance": {"n_variants": 5}}
        p = types.SimpleNamespace(bundle=types.SimpleNamespace(store_id="OGS-00042"), root=root,
                                  review=types.SimpleNamespace(candidate=candidate))
        observed = publish_correction._observed(p, "passed", 1.0)
        self.assertEqual({key: observed[key] for key in ("n_variants", "has_hm3", "has_rho", "has_clumps",
                                                         "n_loci_5e8", "n_unclumped_5e8", "n_top_hits")},
                         {"n_variants": 7, "has_hm3": True, "has_rho": True, "has_clumps": True,
                          "n_loci_5e8": 5, "n_unclumped_5e8": 2, "n_top_hits": None})

    def test_a_release_without_a_position_sidecar_records_no_count_rather_than_the_provenance_s(self) -> None:
        import types

        from ogstores import paths, publish_correction
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        paths.partial_store_path("OGS-00042", root=root).mkdir(parents=True)
        p = types.SimpleNamespace(bundle=types.SimpleNamespace(store_id="OGS-00042"), root=root,
                                  review=types.SimpleNamespace(candidate={"provenance": {"n_variants": 5}}))
        self.assertIsNone(publish_correction._observed(p, "passed", 1.0)["n_variants"])


class TestTheCorrectionsWorkFiles(unittest.TestCase):
    """The derived manifest a correction refreshes inside its publication, and the producer it records (#619)."""

    def setUp(self) -> None:
        from ogstores import paths
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.work = paths.work_dir("OGS-00042", root=self.root)
        self.work.mkdir(parents=True)
        self.staged = self.work / "correction-T"
        self.staged.mkdir()
        self.archive = self.root / "OGS-00042" / "replaced" / "T"
        for name, old, new in (("analyses.tsv", "old\n", "new\n"), ("analyses.exclusions.json", "{}\n", '{"a": 1}\n')):
            (self.work / name).write_text(old)
            (self.staged / name).write_text(new)
        self.files = {name: {"before": self.sha(self.work / name), "after": self.sha(self.staged / name)}
                      for name in ("analyses.tsv", "analyses.exclusions.json")}

    @staticmethod
    def sha(path: Path) -> str:
        import hashlib
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def apply(self) -> None:
        from ogstores import register

        def stuck(state: str) -> register.PublicationError:
            return register.PublicationError(state)

        register._apply_correction_work({"staged": str(self.staged), "files": self.files}, "OGS-00042", self.root,
                                        self.archive, stuck)

    def test_the_new_files_replace_the_old_which_the_archive_keeps(self) -> None:
        self.apply()
        self.assertEqual((self.work / "analyses.tsv").read_text(), "new\n")
        self.assertEqual((self.archive / "work" / "analyses.tsv").read_text(), "old\n")
        self.assertFalse(self.staged.exists())
        self.apply()  # a recovery after it finished finds nothing to do

    def test_the_staged_files_and_their_directory_entry_are_durable_before_the_marker_names_them(self) -> None:
        import shutil
        from types import SimpleNamespace
        from ogstores import manifest, publish_correction, run
        shutil.rmtree(self.staged)

        def materialise(source: Path, out: Path, sidecar: Path) -> Any:
            out.write_text("new\n")
            return SimpleNamespace(to_dict=lambda: {})

        synced: list[str] = []
        p = SimpleNamespace(bundle=SimpleNamespace(store_id="OGS-00042", analyses_path=self.root / "bundle.tsv"),
                            root=self.root, stamp="T")
        with mock.patch.object(manifest, "materialise_build_manifest", side_effect=materialise), \
                mock.patch.object(run, "fsync_dir", side_effect=lambda d: synced.append(str(d))), \
                mock.patch.object(publish_correction, "_fsync_file", side_effect=lambda f: synced.append(str(f))):
            staged = publish_correction._stage_work(p)
        self.assertEqual(staged["staged"], str(self.staged))
        self.assertEqual(synced[-4:], [str(self.staged / "analyses.tsv"), str(self.staged / "analyses.exclusions.json"),
                                  str(self.staged), str(self.work)])

    def test_a_recovery_after_one_file_was_written_finishes_the_other(self) -> None:
        (self.work / "analyses.tsv").write_text("new\n")
        self.apply()
        self.assertEqual((self.work / "analyses.exclusions.json").read_text(), '{"a": 1}\n')

    def test_a_file_that_is_neither_refuses(self) -> None:
        from ogstores import register
        (self.work / "analyses.tsv").write_text("other\n")
        with self.assertRaisesRegex(register.PublicationError, "neither the file the correction replaces"):
            self.apply()

    def test_a_correction_register_record_stands_as_the_completion_producer(self) -> None:
        record = {"success": True, "correction": {"producer": "correction"}}
        inputs = [Path("/r/correction.json"), Path("/r/completion-validate.json")]
        self.assertTrue(amendment.corrected_by(record, inputs))
        self.assertFalse(amendment.corrected_by({**record, "success": False}, inputs))
        self.assertFalse(amendment.corrected_by(record, inputs[1:]))
        self.assertFalse(amendment.corrected_by({"success": True, "correction": {}}, inputs))


class TestACorrectedCompletionPhase(CorrectionTestCase):
    """After a correction publishes, ordinary runs see its work files and its review as the phase's producer (#619)."""

    def setUp(self) -> None:
        import hashlib
        import json
        from ogstores import paths
        super().setUp()
        self.artifacts = self.scratch / "artifacts"
        materialise_work(self.root, self.artifacts)
        records = paths.record_path(STORE_ID, "correction", root=self.artifacts).parent
        records.mkdir(parents=True, exist_ok=True)
        (records / "correction.json").write_text("{}")
        sha = {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in (
            ("manifest_sha256", paths.build_manifest_path(STORE_ID, root=self.artifacts)),
            ("exclusions_sha256", paths.build_manifest_sidecar_path(STORE_ID, root=self.artifacts)))}
        self.register = {"success": True, "inputs": [str(records / "correction.json"),
                                                     str(records / "completion-validate.json")],
                         "correction": {"producer": "correction", **sha}}
        self.register_p = records / "completion-register.json"
        self.register_p.write_text(json.dumps(self.register))

    def test_a_published_correction_is_current(self) -> None:
        self.assertTrue(amendment.correction_current(self.load(), self.artifacts))
        self.assertTrue(amendment.increment_work_current(self.load(), self.artifacts))
        self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])

    def test_work_files_no_publication_wrote_are_not_current(self) -> None:
        from ogstores import paths
        paths.build_manifest_sidecar_path(STORE_ID, root=self.artifacts).write_text('{"dropped": []}\n')
        self.assertFalse(amendment.correction_current(self.load(), self.artifacts))
        self.assertTrue(any("is not the file the correction's publication recorded" in c
                            for c in amendment.membership_changes(self.load(), self.artifacts)))

    def test_a_pending_marker_or_a_missing_review_record_is_not_current(self) -> None:
        from ogstores import paths
        (paths.record_path(STORE_ID, "correction", root=self.artifacts)).unlink()
        self.assertFalse(amendment.correction_current(self.load(), self.artifacts))
        self.setUp()
        paths.publication_marker(STORE_ID, root=self.artifacts).write_text("{}")
        self.assertFalse(amendment.correction_current(self.load(), self.artifacts))


class TestAPostStepDeclaredAfterACorrection(TestACorrectedCompletionPhase):
    """A post step the recipe declares after a correction is new work, never "Nothing to be done" (#619 review 2).

    The correction's record names the post steps the accepted splices ran
    (`post_steps`, read from the candidate). A declared step outside that set,
    with no record of its own, is planned through the post-addition route, with
    the correction record standing for the phase's producer; a record that
    names no `post_steps` is refused, naming it.
    """

    def setUp(self) -> None:
        import json
        from ogstores import paths
        from ogstores.plan import plan
        super().setUp()
        paths.store_path(STORE_ID, root=self.artifacts).mkdir(parents=True, exist_ok=True)
        self.records = paths.record_path(STORE_ID, "correction", root=self.artifacts).parent
        self.register_p.write_text(json.dumps({**self.register, "exit_code": 0}))
        (self.records / "correction.json").write_text(json.dumps(
            {"success": True, "exit_code": 0, "post_steps": ["completion-overview"]}))
        validate = next(s for s in plan(self.load(), artifact_root=self.artifacts) if s.name == "completion-validate")
        (self.records / "completion-validate.json").write_text(json.dumps(
            {"success": True, "exit_code": 0, "planned_argv": validate.argv, "argv": validate.argv}))

    def declare_rho(self) -> None:
        import yaml
        path = self.load().root / "build.yaml"
        recipe = yaml.safe_load(path.read_text())
        recipe["post"]["rho"] = True
        path.write_text(yaml.safe_dump(recipe, sort_keys=False))

    def test_the_post_steps_the_correction_ran_are_current(self) -> None:
        from ogstores import post_additions
        self.assertEqual(post_additions.uncovered_post_steps(self.load(), self.artifacts), [])
        self.assertIsNone(post_additions.assess(self.load(), self.artifacts))

    def test_a_newly_declared_post_step_is_planned_through_the_post_addition_route(self) -> None:
        from ogstores import post_additions
        self.declare_rho()
        assessment = post_additions.assess(self.load(), self.artifacts)
        self.assertIsNotNone(assessment, "the post-addition route takes it")
        self.assertIn("completion-rho", [s.name for s in assessment.missing])
        self.assertNotIn("complete", [s.name for s in assessment.steps], "the correction stands for the producer")
        self.assertEqual(post_additions.uncovered_post_steps(self.load(), self.artifacts), ["completion-rho"])

    def test_a_correction_record_without_its_post_steps_is_refused_by_name(self) -> None:
        import json
        from ogstores import post_additions
        (self.records / "correction.json").write_text(json.dumps({"success": True, "exit_code": 0}))
        self.declare_rho()
        with self.assertRaisesRegex(post_additions.PostAdditionRefused, r"correction\.json.*post_steps"):
            post_additions.assess(self.load(), self.artifacts)

    def test_the_correction_records_the_post_steps_the_candidate_holds(self) -> None:
        from ogstores import publish_correction
        from ogstores.plan import plan
        candidate = self.scratch / "candidate"
        (candidate / "dense" / "data.zarr" / "indexed_subsets" / "hm3").mkdir(parents=True)
        (candidate / "dense" / "data.zarr" / "rho").mkdir()
        (candidate / "data.zarr" / "top_hits" / "p_5e_08" / "clumps").mkdir(parents=True)
        (candidate / "overview.html").write_text("")
        steps = [s for s in plan(self.load(), artifact_root=self.artifacts) if s.phase == "completion"]
        self.declare_rho()
        steps = [s for s in plan(self.load(), artifact_root=self.artifacts) if s.phase == "completion"]
        self.assertEqual(publish_correction.post_steps_held(steps, candidate), ["completion-overview", "completion-rho"])
        (candidate / "dense" / "data.zarr" / "rho").rmdir()
        self.assertEqual(publish_correction.post_steps_held(steps, candidate), ["completion-overview"])


# ---------------------------------------------------------------------------
# An effect-scale correction (ADR 0046 §10): `opengwasdb rescale-effects` makes the release,
# and `publish-correction` publishes it as the third same-ID outcome, `effect_scale_corrected`.

PARENT_ID = "OGS-00091-c"
RESCALED_ID = "OGS-00091-s-20261227T120000Z"
RESCALE_SCHEMA = "ogstores-effect-rescale-acceptance-v1"
#: The bundle carries seven of the engine's eight scale columns; it has no `original_sd_dispersion`.
SCALE_BUNDLE_COLUMNS = (*COLUMNS, "original_sd", "n_cases", "n_controls", REASON_COLUMN)
#: `opengwasdb rescale-effects`' reviewed table (engine `effect_rescale.TABLE_COLUMNS`).
RESCALE_TABLE_HEADER = ("analysis_id", "basis", "stored_effect_scale", "n_cases", "n_controls", "source", "reason")
#: The table with a `divide_sd` row: the unit its source measured the trait in, last (`UNIT_TABLE_COLUMNS`).
UNIT_TABLE_HEADER = (*RESCALE_TABLE_HEADER, "source_unit")
#: The engine's own analyses.tsv: some of the bundle's columns, and one the bundle has not.
STORE_COLUMNS = ("analysis_id", "analysis_index", "stored_effect_scale", "original_effect_scale", "original_sd",
                 "original_sd_method", "sample_size_kind", "sample_size_scope", "sample_size", "n_cases",
                 "n_controls", "n_hits_5e8")
SCALE_COLUMNS = ("stored_effect_scale", "original_effect_scale", "original_sd", "original_sd_method",
                 "original_sd_dispersion", "sample_size_kind", "n_cases", "n_controls")
REASON = "log odds divided by a phenotype SD the trait does not have (#643)"
#: A1 was log odds divided by an SD of 2.5: its row before and after, as the engine writes them.
A1_BEFORE = {"stored_effect_scale": "sd", "original_effect_scale": "sd", "original_sd": "2.5",
             "original_sd_method": "estimated_from_source_maf", "original_sd_dispersion": "",
             "sample_size_kind": "total", "n_cases": "", "n_controls": ""}
A1_AFTER = {"stored_effect_scale": "log_or", "original_effect_scale": "log_or", "original_sd": "",
            "original_sd_method": "binary_trait", "original_sd_dispersion": "",
            "sample_size_kind": "case_control", "n_cases": "300", "n_controls": "700"}
#: A1 as OGS-00009's ordered traits were: declared standardised, on its own unit, no build divided it.
#: `divide_sd` measured an implied SD of 0.4 from its SEs, so its factor is 1/0.4 = 2.5 (engine ADR 0122).
DIVIDE_BEFORE = {"stored_effect_scale": "sd", "original_effect_scale": "sd", "original_sd": "",
                 "original_sd_method": "declared_standardised", "original_sd_dispersion": "",
                 "sample_size_kind": "total", "n_cases": "", "n_controls": ""}
UNIT = "ordered category code"
DIVIDE_AFTER = {**DIVIDE_BEFORE, "original_effect_scale": UNIT, "original_sd": "0.4",
                "original_sd_method": "estimated_from_source_maf", "original_sd_dispersion": "0.0005"}
IMPLIED = {"sd": 0.4, "dispersion": 0.0005, "cells": 20000}
DIVIDE_LINE = {"analysis_id": "A1", "basis": "divide_sd", "factor": 2.5, "from": dict(DIVIDE_BEFORE),
               "to": dict(DIVIDE_AFTER), "source": "UK Biobank Showcase", "reason": "ordered codes labelled SD",
               "opengwasdb_version": "0.47.0", "at": "2026-12-27T12:00:00+00:00", "implied_sd": dict(IMPLIED),
               "source_unit": UNIT}
DIVIDE_ROW = {"analysis_id": "A1", "basis": "divide_sd", "stored_effect_scale": "sd", "n_cases": "", "n_controls": "",
              "source": "UK Biobank Showcase", "reason": "ordered codes labelled SD", "source_unit": UNIT}
DIVIDE_ERRATUM = ("A1 held ordered category codes labelled SD units; it is now per SD, estimated from the study's SEs, "
                  "of the trait in its own coding.")
#: A1 as OGS-00011's 112 were (engine ADR 0122, decisions 21-27): its SD estimated at a `sample_size` its file's
#: per-variant N contradict. `correct_sd` measured 0.4 at each cell's own N, above a 10% frequency floor, so its SD
#: becomes 2.5 x 0.4 = 1 and its factor 2.5; the line records the same cells at the recorded N, every frequency's
#: cells, the table's evidence and, where the table typed one N, that N.
EVIDENCE = "n is 4,169 on most rows, against a recorded total of 4,180; the SEs give 1.00 at the file's n"
STORED_N = {"min": 1842, "median": 4169.0, "max": 4180}
CORRECT_AFTER = {**A1_BEFORE, "original_sd": "1", "original_sd_dispersion": "0.00125"}
CORRECT_LINE = {"analysis_id": "A1", "basis": "correct_sd", "factor": 2.5, "from": dict(A1_BEFORE),
                "to": dict(CORRECT_AFTER), "source": "opengwasdb-stores#647", "reason": "SD estimated at the wrong N",
                "opengwasdb_version": "0.48.0", "at": "2026-12-28T12:00:00+00:00",
                "implied_sd": {**IMPLIED, "n": dict(STORED_N), "maf_min": 0.1},
                "implied_sd_at_sample_size": {"sd": 0.39, "dispersion": 0.0006, "cells": 20000},
                "implied_sd_all_frequencies": {"sd": 0.41, "dispersion": 0.0007, "cells": 36323, "n": dict(STORED_N)},
                "stored_n_evidence": EVIDENCE}
CORRECT_ROW = {"analysis_id": "A1", "basis": "correct_sd", "stored_effect_scale": "sd", "n_cases": "", "n_controls": "",
               "source": "opengwasdb-stores#647", "reason": "SD estimated at the wrong N", "stored_n_evidence": EVIDENCE}
#: The same measured at one N the table typed (decision 26): every cell at 5,000.
TYPED = {"min": 5000, "median": 5000.0, "max": 5000}
TYPED_LINE = {**CORRECT_LINE, "implied_sd": {**CORRECT_LINE["implied_sd"], "n": dict(TYPED)},
              "implied_sd_all_frequencies": {**CORRECT_LINE["implied_sd_all_frequencies"], "n": dict(TYPED)},
              "n": "5000"}
TYPED_ROW = {**CORRECT_ROW, "n": "5000"}
#: The same where A1's frequencies are the EUR completion panel's, its SD estimated from them (decision 28): the line
#: names the panel and holds implied_sd in four frequency bands, each within 2% of it, together its 20,000 cells.
PANEL = {"ld_panel_id": "OGL-00007", "ancestry": "EUR"}
PANEL_EVIDENCE = EVIDENCE + "; its frequencies are OGL-00007's, the EUR panel, as A1 is EUR"
PANEL_BEFORE = {**A1_BEFORE, "original_sd_method": "estimated_from_reference_maf"}
BANDS = {"bands": [{"maf_min": low, "maf_max": high, "sd": sd, "dispersion": 0.0005, "cells": cells,
                    "n": dict(STORED_N)}
                   for (low, high), sd, cells in zip(((0.1, 0.2), (0.2, 0.3), (0.3, 0.4), (0.4, 0.5)),
                                                     (0.402, 0.399, 0.4, 0.398), (8000, 5000, 4000, 3000))],
         "within": 0.02}
PANEL_LINE = {**CORRECT_LINE, "from": dict(PANEL_BEFORE), "to": {**CORRECT_AFTER, "original_sd_method":
                                                                 "estimated_from_reference_maf"},
              "stored_n_evidence": PANEL_EVIDENCE, "frequency_panel": dict(PANEL),
              "implied_sd_by_frequency": BANDS}
PANEL_ROW = {**CORRECT_ROW, "stored_n_evidence": PANEL_EVIDENCE}
#: A1 per SD at its source and divided by an SD a build estimated (engine ADR 0122, decisions 29-34): `undo_estimate`
#: multiplies by that SD, 2.5, and records the study's own N, 900 for 1000, with its evidence.
N_EVIDENCE = "all rows of its file give n 900; the recorded total of 1,000 is the study's"
OWN_N = {**IMPLIED, "sd": 1.0, "n": {"min": 900, "median": 900.0, "max": 900}, "maf_min": 0.1}
UNDO_AFTER = {**A1_BEFORE, "original_effect_scale": "sd", "original_sd": "", "original_sd_dispersion": "",
              "original_sd_method": "declared_standardised"}
UNDO_LINE = {"analysis_id": "A1", "basis": "undo_estimate", "factor": 2.5, "from": dict(A1_BEFORE),
             "to": dict(UNDO_AFTER), "source": "opengwasdb-stores#643", "reason": "already per SD",
             "opengwasdb_version": "0.53.0", "at": "2026-12-30T12:00:00+00:00", "implied_sd": dict(OWN_N),
             "source_unit": "inverse normal transformed"}
UNDO_ROW = {"analysis_id": "A1", "basis": "undo_estimate", "stored_effect_scale": "sd", "n_cases": "",
            "n_controls": "", "source": "opengwasdb-stores#643", "reason": "already per SD", "sd_to_undo": "2.5",
            "source_unit": "inverse normal transformed"}
#: A1 an interaction, divided by an SD a build estimated, put per its trait's published SD or, where its study
#: standardised the trait, per that (engine ADR 0122, decisions 35-38): `known_sd` reads no cell.
KNOWN = {"trait_sd": "12.5", "trait_sd_evidence": "SD of 12.5 mmHg in table S2"}
KNOWN_AFTER = {**A1_BEFORE, "original_sd": "12.5", "original_sd_dispersion": "", "original_sd_method": "source_provided"}
KNOWN_LINE = {**{k: v for k, v in UNDO_LINE.items() if k not in ("implied_sd", "source_unit")}, "basis": "known_sd",
              "factor": 2.5 / 12.5, "to": dict(KNOWN_AFTER), **KNOWN}
KNOWN_ROW = {**{k: v for k, v in UNDO_ROW.items() if k not in ("sd_to_undo", "source_unit")}, "basis": "known_sd", **KNOWN}
RANKED = {"trait_sd": "1", "trait_sd_evidence": "residuals rank-transformed to normality"}
RANKED_LINE = {**KNOWN_LINE, "factor": 2.5, "to": dict(UNDO_AFTER), **RANKED}
RANKED_ROW = {**KNOWN_ROW, **RANKED}
NEW_N = {"sample_size": "900", "completion_reference_n": "900"}
OLD_N = {"sample_size": "1000", "completion_reference_n": "1000"}
UNDO_N_LINE = {**UNDO_LINE, "from": {**A1_BEFORE, **OLD_N}, "to": {**UNDO_AFTER, **NEW_N},
               "sample_size_evidence": N_EVIDENCE}
UNDO_N_ROW = {**UNDO_ROW, "sample_size": "900", "sample_size_evidence": N_EVIDENCE}
#: The same argued from its numbers, its undone cells implying an SD far from 1, and why.
ARGUED = {"numeric_argument": "an SD of 2.5 fits no unit of the trait", "beyond_tolerance": "a trio model"}
ARGUED_LINE = {**{k: v for k, v in UNDO_LINE.items() if k != "source_unit"}, **ARGUED,
               "implied_sd": {**OWN_N, "sd": 1.4}}
ARGUED_ROW = {**{k: v for k, v in UNDO_ROW.items() if k != "source_unit"}, **ARGUED}
ONLY_N_LINE = {k: v for k, v in {**UNDO_N_LINE, "basis": "sample_size_only", "factor": 1.0,
                                 "to": {**A1_BEFORE, **NEW_N}}.items() if k not in ("implied_sd", "source_unit")}

#: What an effect means beside its scale (ADR 0047): a line that sets one label holds all five on both sides.
LABELS = ("effect_unit", "effect_type", "effect_exposure", "effect_exposure_unit", "effect_derivation")
NO_LABELS = dict.fromkeys(LABELS, "")
BY_SMOKING = {**NO_LABELS, "effect_type": "interaction", "effect_exposure": "current smoking",
              "effect_exposure_unit": "yes or no"}
#: A1's labels alone set (`labels_only`): no cell and no scale column moves.
LABELS_LINE = {"analysis_id": "A1", "basis": "labels_only", "factor": 1.0, "from": {**A1_BEFORE, **NO_LABELS},
               "to": {**A1_BEFORE, **BY_SMOKING}, "source": "paper", "reason": "an interaction, not a main effect",
               "opengwasdb_version": "0.54.0", "at": "2026-12-30T12:00:00+00:00"}
LABELS_ROW = {"analysis_id": "A1", "basis": "labels_only", "stored_effect_scale": "sd", "n_cases": "",
              "n_controls": "", "source": "paper", "reason": "an interaction, not a main effect",
              **{k: v for k, v in BY_SMOKING.items() if v}}
#: A1's SD undone to the source's own unit, which its label names.
MMHG = {**NO_LABELS, "effect_unit": "mmHg"}
UNITS_AFTER = {**A1_BEFORE, "stored_effect_scale": "source_units", "original_effect_scale": "mmHg", "original_sd": "",
               "original_sd_method": "unavailable"}
UNITS_LINE = {**LABELS_LINE, "basis": "undo_sd", "factor": 2.5, "to": {**UNITS_AFTER, **MMHG}}
UNITS_ROW = {**{k: v for k, v in LABELS_ROW.items() if k not in LABELS}, "basis": "undo_sd",
             "stored_effect_scale": "source_units", "effect_unit": "mmHg"}
#: A1 on the log odds scale, its case counts not known: `unknown` in the table, blank in the record.
UNCOUNTED_AFTER = {**A1_AFTER, "sample_size_kind": "total", "n_cases": "", "n_controls": ""}
UNCOUNTED_LINE = {**LABELS_LINE, "basis": "undo_sd", "factor": 2.5, "from": dict(A1_BEFORE), "to": UNCOUNTED_AFTER}
UNCOUNTED_ROW = {**{k: v for k, v in UNITS_ROW.items() if k != "effect_unit"}, "stored_effect_scale": "log_or",
                 "n_cases": "unknown", "n_controls": "unknown"}


#: Where the fixture Store keeps each copy of its SEs, as the engine lays a Hybrid out: the Dense plane, the
#: Overflow by variant, one Top-Hit tier and one Indexed Variant Subset. The fixture engine answers from them.
PLANE = "dense/data.zarr/se/c/0"
OVERFLOW = "data.zarr/ragged/by_variant/se/c/0"
TOP_HITS = "data.zarr/top_hits/p_5e_08/se/c/0"
#: The 5e-8 tiers a Hybrid holds: its Overflow's, at the root, and its Dense Component's.
TIERS = ("data.zarr/top_hits/p_5e_08", "dense/data.zarr/top_hits/p_5e_08")
SUBSET = "dense/data.zarr/indexed_subsets/hm3/se/c/0"
SUBSET_ATTRS = "dense/data.zarr/indexed_subsets/hm3/zarr.json"
WINDOWS = ["1:1-1600000"]


def _store_fingerprint(store: Path) -> dict[str, Any]:
    """Like the engine's (opengwasdb ADR 0112 §9): what the files are and their sizes, never the plane bytes."""
    import hashlib
    seen = "".join(f"{f.relative_to(store)}:{f.stat().st_size};" for f in sorted(store.rglob("*")) if f.is_file())
    meta = (store / "manifest.json").read_bytes() + (store / "analyses.tsv").read_bytes()
    return {"algorithm": "fixture-fingerprint-v1", "n_files": len(list(store.rglob("*"))),
            "sha256": hashlib.sha256(seen.encode() + meta).hexdigest()}


@functools.lru_cache(maxsize=None)
def _offsets_files(counts: tuple[int, ...]) -> tuple[tuple[str, bytes], ...]:
    """The Overflow's `ragged/offsets` array as the engine writes it: where each Analysis's cells start."""
    import numpy as np
    import zarr
    scratch = Path(tempfile.mkdtemp())
    try:
        data = np.concatenate([[0], np.cumsum(counts)]).astype("int64")
        zarr.create_array(str(scratch), data=data, chunks=(len(data),))
        return tuple((str(f.relative_to(scratch)), f.read_bytes()) for f in sorted(scratch.rglob("*")) if f.is_file())
    finally:
        shutil.rmtree(scratch)


@functools.lru_cache(maxsize=None)
def _tier_files(hits: tuple[tuple[int, int, float, float, float], ...]) -> tuple[tuple[str, bytes], ...]:
    """A top-hit tier's files as the engine writes one: Zarr arrays in Analysis order, with `analysis_offsets`."""
    import numpy as np
    import zarr
    ordered = sorted(hits, key=lambda c: (c[1], c[0]))
    scratch = Path(tempfile.mkdtemp())
    try:
        group = zarr.open_group(str(scratch), mode="w")
        columns = {"variant_index": ("uint32", [c[0] for c in ordered]), "z": ("float32", [c[2] for c in ordered]),
                   "se": ("float32", [c[3] for c in ordered]), "eaf": ("float32", [c[4] for c in ordered]),
                   "analysis_index": ("uint32", [c[1] for c in ordered]),
                   "analysis_offsets": ("uint64", np.concatenate(
                       [[0], np.cumsum(np.bincount([c[1] for c in ordered], minlength=2))]))}
        for name, (dtype, values) in columns.items():
            group.create_array(name, data=np.asarray(values, dtype=dtype), chunks=(max(len(values), 1),))
        return tuple((str(f.relative_to(scratch)), f.read_bytes())
                     for f in sorted(scratch.rglob("*")) if f.is_file())
    finally:
        shutil.rmtree(scratch)


def _cells(root: Path, part: str) -> list[list[Any]]:
    import json
    path = root / part
    return json.loads(path.read_text()) if path.is_file() else []


@contextlib.contextmanager
def rescale_stream(argv: list[str]) -> Any:
    """The fixture engine's answer as the stream `store_info.stream_engine` reads; a failure refuses."""
    result = rescale_engine(argv)
    if result.returncode != 0:
        raise ValueError(result.stderr)
    yield io.StringIO(result.stdout)


def rescale_engine(argv: Any) -> subprocess.CompletedProcess[str]:
    """`opengwasdb info` and the read-back queries for a fake Hybrid; a whole-store digest is refused.

    The digest is refused because the route must read no whole plane (the budget): any call for one fails.
    A Hybrid's regional PheWAS is its plane's cells and its Overflow's; its Dense Component's is the plane's.
    """
    import json
    argv = list(argv)
    command, store = argv[1], Path(argv[2])
    root = store.parent if store.name == "dense" else store

    def answer(cells: list[list[Any]]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, json.dumps(phewas([tuple(c) for c in cells])), "")

    if command == "query-range-phewas":
        return answer(_cells(root, PLANE) + ([] if store.name == "dense" else _cells(root, OVERFLOW)))
    if command == "query-analysis":
        subset = argv[argv.index("--indexed-subset") + 1]
        mapped = json.loads((root / "manifest.json").read_text())["analysis_map"]
        index = next(e["analysis_index"] for e in mapped if e["analysis_id"] == argv[3])
        return answer([c for c in _cells(root, f"dense/data.zarr/indexed_subsets/{subset}/se/c/0") if c[1] == index])
    if command != "info" or "--content-digest" in argv:
        return subprocess.CompletedProcess(argv, 2, "", f"the fixture engine does not run {argv[1:]}")
    payload = json.loads((store / "manifest.json").read_text())
    analysis_map = payload.pop("analysis_map")
    if "--fingerprint" in argv:
        payload["fingerprint"] = _store_fingerprint(store)
    if "--analysis-map" in argv:
        payload["analysis_map"] = analysis_map
    return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")


def store_row(analysis_id: str, index: int, **scale: str) -> dict[str, str]:
    """An Analysis's row in the engine's analyses.tsv."""
    return {"analysis_id": analysis_id, "analysis_index": str(index), "sample_size_scope": "analysis_level",
            "sample_size": "1000", "n_hits_5e8": "3", **scale}


def store_table(rows: list[dict[str, str]], columns: tuple[str, ...]) -> str:
    return "\t".join(columns) + "\n" + "".join("\t".join(r.get(c, "") for c in columns) + "\n" for r in rows)


def phewas(rows: list[tuple[int, int, float, float, float]]) -> list[dict[str, Any]]:
    """`query-range-phewas --format json` rows: (variant_index, analysis_index, z, se, eaf); beta is z times se."""
    return [{"variant_index": v, "analysis_index": a, "z": z, "se": se, "beta": z * se, "pval": 0.01,
             "log10_p": -2.0, "eaf": eaf, "association_status": "observed"} for v, a, z, se, eaf in rows]


A2_STORE = {**{k: v for k, v in A1_BEFORE.items() if k != "original_sd_dispersion"}, "original_sd": "",
            "original_sd_method": "declared_standardised"}
#: Stored SEs, (variant_index, analysis_index, z, se, eaf): A1's times its factor of 2.5 (0.125 to 0.3125, 0.25
#: to 0.625, 0.5 to 1.25) are exactly representable in float16; A2's are unchanged.
PARENT_CELLS = [(0, 0, 4.0, 0.125, 0.3), (0, 1, -2.0, 0.25, 0.3), (1, 0, 1.0, 0.5, 0.6), (1, 1, 0.5, 0.25, 0.6)]
RESCALED_CELLS = [(0, 0, 4.0, 0.3125, 0.3), (0, 1, -2.0, 0.25, 0.3), (1, 0, 1.0, 1.25, 0.6), (1, 1, 0.5, 0.25, 0.6)]
PARENT_OVERFLOW = [(2, 0, 3.0, 0.25, 0.4), (2, 1, 1.0, 0.5, 0.4)]
RESCALED_OVERFLOW = [(2, 0, 3.0, 0.625, 0.4), (2, 1, 1.0, 0.5, 0.4)]
PARENT_TOP_HITS = [(0, 0, 4.0, 0.125, 0.3), (0, 1, -2.0, 0.25, 0.3)]
RESCALED_TOP_HITS = [(0, 0, 4.0, 0.3125, 0.3), (0, 1, -2.0, 0.25, 0.3)]
PARENT_SUBSET = [(0, 0, 4.0, 0.125, 0.3), (1, 0, 1.0, 0.5, 0.6), (0, 1, -2.0, 0.25, 0.3)]
RESCALED_SUBSET = [(0, 0, 4.0, 0.3125, 0.3), (1, 0, 1.0, 1.25, 0.6), (0, 1, -2.0, 0.25, 0.3)]


class TestAnEffectScaleCorrection(unittest.TestCase):
    """`publish-correction` publishes a rescaled release (ADR 0046 §10) through the correction route.

    The producer is `opengwasdb rescale-effects` instead of a completion and its splices. The owner
    accepts the reviewed table the command read, kept in the bundle, by its checksum. The registry
    holds the engine's own record (`provenance.effect_rescale`) to that table, the release's rows to
    its parent's, and reads a sample back; the bundle rows take the corrected scale columns.
    """

    #: A1's scale columns in the parent and the bundle; `divide` sets those of an Analysis declared standardised.
    A1_FROM: dict[str, str] = A1_BEFORE

    def setUp(self) -> None:
        import json
        from ogstores import engine, paths, runtime, store_info
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name)
        self.registry = self.scratch / "stores"
        self.registry.mkdir()
        a1 = {**row("A1"), **{k: v for k, v in self.A1_FROM.items() if k != "original_sd_dispersion"}}
        a2 = {**row("A2"), "original_sd": "", "n_cases": "", "n_controls": ""}
        self.root = write_hybrid_bundle(self.registry, rows=[a1, a2, row("X1", excluded="no_build_eligible_rows")],
                                        columns=SCALE_BUNDLE_COLUMNS)
        self.artifacts = self.scratch / "artifacts"
        materialise_work(self.root, self.artifacts)
        self.records = paths.record_path(STORE_ID, "correction", root=self.artifacts).parent
        self.records.mkdir(parents=True, exist_ok=True)
        complete = self.records / "complete.json"
        complete.write_text(json.dumps({"step": "complete", "success": True}))
        from ogstores.plan import plan
        build = next(s for s in plan(self.load(), artifact_root=self.artifacts) if s.name == "build")
        (self.records / "build.json").write_text(json.dumps(
            {"step": "build", "success": True, "exit_code": 0, "planned_argv": list(build.argv)}))
        (self.records / "register.json").write_text(json.dumps(
            {"step": "register", "success": True, "inputs": [str(self.records / "build.json")]}))
        (self.records / "completion-validate.json").write_text(json.dumps({"step": "completion-validate"}))
        (self.records / "completion-register.json").write_text(json.dumps(
            {"step": "completion-register", "success": True, "exit_code": 0, "inputs": [str(complete)]}))
        (self.root / "validation.yaml").write_text(yaml.safe_dump(
            {"status": "passed", "checks": {"store": "passed"}, "warnings": [],
             "observed": {"release_id": PARENT_ID}}), encoding="utf-8")
        self.live = paths.store_path(STORE_ID, root=self.artifacts)
        self.staged = self.live.parent / "store.opengwasdb.rescaled"
        self.marker = paths.publication_marker(STORE_ID, root=self.artifacts)
        identity = engine.EngineIdentity(executable="/fake/bin/opengwasdb", commit="c" * 40, version="0.44.0")
        for patcher in (mock.patch.object(store_info, "_default_runner", rescale_engine),
                        mock.patch.object(store_info, "_default_stream", rescale_stream),
                        mock.patch.object(engine, "identify", return_value=identity),
                        mock.patch.object(runtime, "verify_runtime_for_releases", return_value=None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    # -- the fixture: a parent, the engine's rescaled copy of it, the table and the acceptance --

    def build(self, *, line: dict[str, Any] | None = None, lines: list[dict[str, Any]] | None = None,
              table_rows: list[dict[str, str]] | None = None, record: Any = "engine",
              entry: dict[str, Any] | None = None, extra_entries: list[dict[str, Any]] = (),
              candidate_rows: list[dict[str, str]] | None = None, candidate_columns: tuple[str, ...] | None = None,
              cells: list[tuple[int, int, float, float, float]] = RESCALED_CELLS,
              parent_cells: list[tuple[int, int, float, float, float]] = PARENT_CELLS,
              overflow: list[tuple[int, int, float, float, float]] = RESCALED_OVERFLOW,
              parent_overflow: list[tuple[int, int, float, float, float]] = PARENT_OVERFLOW,
              top_hits: list[tuple[int, int, float, float, float]] = RESCALED_TOP_HITS,
              parent_top_hits: list[tuple[int, int, float, float, float]] = PARENT_TOP_HITS,
              dense_top_hits: list[tuple[int, int, float, float, float]] | None = None,
              overflow_counts: tuple[int, int] | None = None,
              subset: list[tuple[int, int, float, float, float]] = RESCALED_SUBSET,
              parent_subset: list[tuple[int, int, float, float, float]] = PARENT_SUBSET,
              parent_state: str = "reference_completed", candidate_state: str = "reference_completed",
              after_copy: Any = None, drop: tuple[str, ...] = (),
              provenance: dict[str, Any] | None = None, accept: dict[str, Any] | None = None,
              shared: dict[str, Any] | None = None, parent_rows: list[dict[str, str]] | None = None,
              parent_columns: tuple[str, ...] | None = None) -> None:
        """Write both releases, the bundle's table and the acceptance; each keyword breaks one thing, but `shared`,
        provenance both releases hold."""
        import hashlib
        import json
        parent_lineage = [{"tool": "opengwasdb complete-hybrid", "source_release_id": "OGS-00091",
                           "added": [], "dropped": [], "n_analyses_before": 2, "n_analyses_after": 2}]
        parent_rows = parent_rows or [
            store_row("A1", 0, **{k: v for k, v in self.A1_FROM.items() if k != "original_sd_dispersion"}),
            store_row("A2", 1, **A2_STORE)]
        self.write_store(self.live, PARENT_ID, parent_rows, parent_columns or STORE_COLUMNS, parent_cells,
                         {"lineage": parent_lineage, "n_variants": 2, **(shared or {})}, overflow=parent_overflow,
                         top_hits=parent_top_hits, dense_top_hits=parent_top_hits, subset=parent_subset,
                         state=parent_state, overflow_counts=overflow_counts)
        # The engine copies the live release, then stamps the copy with the live release's fingerprint.
        shutil.rmtree(self.staged, ignore_errors=True)
        shutil.copytree(self.live, self.staged, copy_function=shutil.copy2)
        if after_copy is not None:
            after_copy()
        parent_fp = _store_fingerprint(self.live)
        default_line = {"analysis_id": "A1", "basis": "undo_sd", "factor": 2.5, "from": dict(self.A1_FROM),
                        "to": dict(A1_AFTER), "source": "paper", "reason": REASON, "opengwasdb_version": "0.44.0",
                        "at": "2026-12-27T12:00:00+00:00"}
        recorded = lines if lines is not None else [line if line is not None else default_line]
        rescale_entry = {"source_release_id": PARENT_ID, "source_fingerprint": parent_fp,
                         "increment_release_id": None, "added": [], "dropped": [], "n_analyses_before": 2,
                         "n_analyses_after": 2, "source_record": None,
                         "reason": f"effect scale corrected for {len(recorded)} Analyses",
                         "tool": "opengwasdb rescale-effects", "opengwasdb_version": "0.44.0",
                         "opengwasdb_git_hash": "e" * 40, "at": "2026-12-27T12:00:00+00:00", **(entry or {})}
        candidate_provenance: dict[str, Any] = {"lineage": [*parent_lineage, *extra_entries, rescale_entry],
                                                "n_variants": 2, **(shared or {}), **(provenance or {})}
        if record == "engine":
            candidate_provenance["effect_rescale"] = {"command": "opengwasdb rescale-effects", "analyses": recorded}
        elif record is not None:
            candidate_provenance["effect_rescale"] = record
        columns = candidate_columns or (*STORE_COLUMNS, "original_sd_dispersion")
        rows = candidate_rows or [store_row("A1", 0, **A1_AFTER), store_row("A2", 1, **A2_STORE)]
        self.write_store(self.staged, RESCALED_ID, rows, columns, cells, candidate_provenance, overflow=overflow,
                         top_hits=top_hits, dense_top_hits=top_hits if dense_top_hits is None else dense_top_hits,
                         subset=subset, state=candidate_state, overflow_counts=overflow_counts)
        table = table_rows if table_rows is not None else [
            {"analysis_id": "A1", "basis": "undo_sd", "stored_effect_scale": "log_or", "n_cases": "300",
             "n_controls": "700", "source": "paper", "reason": REASON}]
        self.table = self.root / "corrections" / "effect-scale-20261227.tsv"
        self.table.parent.mkdir(exist_ok=True)
        # The optional columns the rows use, in the order the engine lists them.
        header = (*RESCALE_TABLE_HEADER,
                  *(c for c in correction_review.RESCALE_OPTIONAL_COLUMNS if any(c in r for r in table)))
        self.table.write_text(store_table(table, header), encoding="utf-8")
        document = {
            "schema": RESCALE_SCHEMA, "store_id": STORE_ID, "reason": "OGS-00091's mislabelled effect scales (#643)",
            "approved": {"by": "explodecomputer", "at": "2026-12-27", "where": "opengwasdb-stores#643"},
            "registered": {"release_id": PARENT_ID, "fingerprint": parent_fp},
            "parent": {"release_id": PARENT_ID, "fingerprint": parent_fp},
            "candidate": {"release_id": RESCALED_ID, "fingerprint": _store_fingerprint(self.staged)},
            "table": {"path": "corrections/effect-scale-20261227.tsv",
                      "sha256": hashlib.sha256(self.table.read_bytes()).hexdigest()},
            "erratum": "A1 was stored divided by an SD it does not have; it is now on the log odds scale.",
            "unsettled": [], "read_back": list(WINDOWS),
            **(accept or {}),
        }
        for key in drop:
            del document[key]
        self.acceptance = self.scratch / "rescale-acceptance.yaml"
        self.acceptance.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        self.bundle_before = (self.root / "analyses.tsv").read_bytes()
        self.validation_before = (self.root / "validation.yaml").read_bytes()

    @staticmethod
    def write_store(path: Path, release_id: str, rows: list[dict[str, str]], columns: tuple[str, ...],
                    cells: list[tuple[int, int, float, float, float]], provenance: dict[str, Any], *,
                    overflow: list[tuple[int, int, float, float, float]],
                    top_hits: list[tuple[int, int, float, float, float]],
                    dense_top_hits: list[tuple[int, int, float, float, float]],
                    subset: list[tuple[int, int, float, float, float]], state: str,
                    overflow_counts: tuple[int, int] | None = None) -> None:
        """A fixture Hybrid. A file whose content is already there is left alone, keeping its time, as the engine
        leaves every file it does not rewrite."""
        import json

        import numpy as np

        def put(part: str, text: str | bytes) -> None:
            target = path / part
            data = text.encode("utf-8") if isinstance(text, str) else text
            if target.is_file() and target.read_bytes() == data:
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        def tier(part: str, hits: list[tuple[int, int, float, float, float]]) -> None:
            for name, data in _tier_files(tuple(hits)):
                put(f"{part}/{name}", data)

        manifest = json.dumps({
            "store_id": STORE_ID, "release_id": release_id, "format_version": "0.3.0", "n_analyses": 2,
            "completion_state": state, "provenance": provenance,
            "analysis_map": [{"analysis_id": "A1", "analysis_index": 0}, {"analysis_id": "A2", "analysis_index": 1}],
        })
        put("manifest.json", manifest)
        put("dense/manifest.json", manifest)
        put("analyses.tsv", store_table(rows, columns))
        put(PLANE, json.dumps(cells))
        put(OVERFLOW, json.dumps(overflow))
        # The variant axis: the plane's variants 0 and 1 and the Overflow's 2, at three positions on chromosome 1.
        for name, array in (("variant_position.npy", np.array([100, 200, 300], dtype="uint32")),
                            ("variant_position_chromosomes.npy", np.array([b"1"], dtype="S2")),
                            ("variant_position_chromosome_offsets.npy", np.array([0, 3], dtype="uint64")),
                            ("dense/dense_to_shared.npy", np.array([0, 1], dtype="int32"))):
            buffer = io.BytesIO()
            np.save(buffer, array)
            put(name, buffer.getvalue())
        counts = overflow_counts or tuple(sum(1 for c in overflow if c[1] == a) for a in (0, 1))
        for name, data in _offsets_files(tuple(counts)):
            put(f"data.zarr/ragged/offsets/{name}", data)
        tier(TIERS[0], top_hits)
        tier(TIERS[1], dense_top_hits)
        put(SUBSET, json.dumps(subset))
        put(SUBSET_ATTRS, json.dumps({"attributes": {"release_id": release_id}}))
        put("dense/data.zarr/eaf/c/0", "frequencies")
        put("overview.html", f"<html>{release_id}</html>")

    # -- the route, and what a refusal must leave --

    def publish(self, **options: Any) -> dict[str, Any]:
        from ogstores import publish_correction
        return publish_correction.publish_correction(STORE_ID, self.staged, self.acceptance,
                                                     registry_root=self.registry, artifact_root=self.artifacts,
                                                     **options)

    def refused(self, fragment: str, **options: Any) -> str:
        from ogstores import publish_correction
        with self.assertRaises(publish_correction.CorrectionPublicationRefused) as caught:
            self.publish(**options)
        self.assertIn(fragment, str(caught.exception))
        self.assert_nothing_published()
        return str(caught.exception)

    def assert_nothing_published(self) -> None:
        import json
        self.assertEqual(json.loads((self.live / "manifest.json").read_text())["release_id"], PARENT_ID)
        self.assertTrue(self.staged.is_dir(), "the staged release is back at its path")
        self.assertFalse(self.marker.exists())
        self.assertEqual((self.root / "analyses.tsv").read_bytes(), self.bundle_before, "bundle rows untouched")
        self.assertEqual((self.root / "validation.yaml").read_bytes(), self.validation_before)

    def bundle_rows(self) -> dict[str, dict[str, str]]:
        return {r["analysis_id"]: r for r in table((self.root / "analyses.tsv").read_text(encoding="utf-8"))}

    def assert_published(self) -> dict[str, Any]:
        import json
        self.assertEqual(json.loads((self.live / "manifest.json").read_text())["release_id"], RESCALED_ID)
        self.assertFalse(self.staged.exists() or self.marker.exists())
        archived = list((self.live.parent / "replaced").glob("*/store.opengwasdb/manifest.json"))
        self.assertEqual([json.loads(a.read_text())["release_id"] for a in archived], [PARENT_ID])
        record = yaml.safe_load((self.root / "validation.yaml").read_text(encoding="utf-8"))
        self.assertEqual(record["observed"]["release_id"], RESCALED_ID)
        return record

    # -- seam 1: published --

    def test_a_rescaled_release_is_published_archived_registered_and_its_erratum_recorded(self) -> None:
        import json
        self.build()
        before = self.bundle_rows()
        self.assertEqual(before["A1"]["stored_effect_scale"], "sd", "the bundle describes the parent")
        record = self.assert_published() if self.publish() else None
        block = record["correction"]
        self.assertEqual(block["outcome"], "effect_scale_corrected")
        self.assertEqual(block["producer"], "correction")
        self.assertEqual(block["erratum"], "A1 was stored divided by an SD it does not have; it is now on the log "
                                           "odds scale.")
        self.assertEqual(block["replaced_release_id"], PARENT_ID)
        self.assertEqual([(a["analysis_id"], a["factor"]) for a in block["rescaled"]], [("A1", 2.5)])
        self.assertEqual(block["table"]["path"], str(self.table))
        register = json.loads((self.records / "completion-register.json").read_text())
        self.assertEqual(register["correction"]["producer"], "correction")
        self.assertEqual([Path(i).name for i in register["inputs"]], ["correction.json"])
        self.assertFalse((self.records / "completion-validate.json").exists(),
                         "the replaced release's validate record went to the archive with it")
        # Later work reads it as current: the amendment check, the post steps, a catalogue's view of membership.
        from ogstores import post_additions
        self.assertTrue(amendment.correction_current(self.load(), self.artifacts))
        self.assertEqual(amendment.published_store_changes(self.load(), self.artifacts), [])
        self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])
        self.assertEqual(post_additions.uncovered_post_steps(self.load(), self.artifacts), [])
        self.assertIsNone(post_additions.assess(self.load(), self.artifacts))

    def test_a_release_completed_again_keeps_the_ids_that_explain_its_build_record(self) -> None:
        """Without them the build record's `--release-id` reads as another build, and every later run is refused."""
        import json
        self.build()
        block = {"source_release_id": "a", "observed_release_id": "b", "build_release_id": "c"}
        validation = self.root / "validation.yaml"
        validation.write_text(yaml.safe_dump(
            {**yaml.safe_load(validation.read_text(encoding="utf-8")), amendment.RECOMPLETION_BLOCK: block}),
            encoding="utf-8")
        self.publish()
        register = json.loads((self.records / "completion-register.json").read_text())
        self.assertEqual([r.get(amendment.RECOMPLETION_BLOCK) for r in (self.assert_published(), register)], [block, block])

    def test_its_record_measures_the_release_s_own_axis_and_what_it_holds(self) -> None:
        """Not the engine's `provenance.n_variants`, which a completed release carries from before completion (#643).

        The fixture's provenance says 2 variants; its axis has 3. It holds the HM3 subset under its Dense
        Component, and neither a Rho Matrix nor Clumps, so their counts are null.
        """
        self.build()
        observed = self.assert_published()["observed"] if self.publish() else {}
        self.assertEqual({key: observed[key] for key in ("n_variants", "has_hm3", "has_rho", "has_clumps",
                                                         "n_loci_5e8", "n_unclumped_5e8")},
                         {"n_variants": 3, "has_hm3": True, "has_rho": False, "has_clumps": False,
                          "n_loci_5e8": None, "n_unclumped_5e8": None})

    def test_its_record_carries_the_counts_a_rescale_cannot_change_and_names_the_engine_that_wrote_it(
        self,
    ) -> None:
        """A rescale adds no association and moves no Z, so the replaced record's `n_associations` and Top-Hit
        count stand (OGS-00011's went null at its first rescale, #643); and the engine that wrote it is the one
        its lineage entry names, commit and all, which the master list publishes (`stores.tsv`)."""
        validation = self.root / "validation.yaml"
        validation.write_text(yaml.safe_dump({**yaml.safe_load(validation.read_text(encoding="utf-8")),
                                              "observed": {"release_id": PARENT_ID, "n_associations": 6,
                                                           "n_top_hits": {"5e-8": 1}}}), encoding="utf-8")
        self.build()
        record = self.assert_published() if self.publish() else {}
        self.assertEqual((record["observed"]["n_associations"], record["observed"]["n_top_hits"]),
                         (6, {"5e-8": 1}))
        self.assertEqual((record["build_environment"]["opengwasdb_commit"],
                          record["build_environment"]["opengwasdb_version"]), ("e" * 40, "0.44.0"))
        from ogstores import index
        row = index.render_stores_row(self.load(), artifact_root=self.artifacts)
        self.assertEqual((row["opengwasdb_rev"], row["n_associations"]), ("e" * 40, "6"))

    def _publish_over_a_resolver_warning(self, built_with: str) -> tuple[str, dict[str, Any]]:
        """The replaced record a build left: its Analyses resolved by 0.14.1, the Store built by `built_with`'s
        commit (as 0.44.0), and the build's resolver-mismatch warning. Publishes a rescale over it."""
        from ogstores import engine, register
        resolver = {"opengwasdb_commit": "1" * 40, "opengwasdb_version": "0.14.1"}
        warning = register.resolver_mismatch(
            {"resolver_engine": resolver},
            engine.EngineIdentity(executable="/fake/bin/opengwasdb", commit=built_with, version="0.44.0"))
        assert warning is not None, "fixture: the build's warning"
        validation = self.root / "validation.yaml"
        validation.write_text(yaml.safe_dump({
            **yaml.safe_load(validation.read_text(encoding="utf-8")), "status": "passed_with_warnings",
            "checks": {"store": "passed_with_warnings"}, "warnings": [warning],
            "validator": {"name": register.VALIDATOR_NAME, "version": "opengwasdb@" + "d" * 40},
            "acceptance": {"resolver_engine": resolver}}), encoding="utf-8")
        self.build()
        return warning, (self.assert_published() if self.publish() else {})

    def test_a_rescale_adds_no_resolver_warning_of_its_own_and_keeps_the_builds(self) -> None:
        """A rescale resolves nothing, so a warning to regenerate the candidate under its engine is wrong advice;
        the build's warning, about the engine that built the cells, stands (#643)."""
        warning, record = self._publish_over_a_resolver_warning("d" * 40)
        self.assertEqual(record["build_environment"]["opengwasdb_commit"], "e" * 40, "fixture: a provable engine")
        self.assertEqual(record["warnings"], [warning])
        self.assertEqual((record["status"], record["checks"]["store"]),
                         ("passed_with_warnings", "passed_with_warnings"))

    def test_a_build_warning_naming_the_rescales_own_engine_still_stands(self) -> None:
        """Built and rescaled by one engine, the build's warning reads as the rescale's would: it is kept."""
        warning, record = self._publish_over_a_resolver_warning("e" * 40)
        self.assertEqual(record["warnings"], [warning])

    def test_a_lineage_entry_with_no_exact_commit_names_none_and_an_unrecorded_count_stays_null(self) -> None:
        """A dirty or unknown engine is not a commit, and a count the replaced record never held is not made up."""
        self.build(entry={"opengwasdb_git_hash": "e" * 40 + "-dirty"})
        record = self.assert_published() if self.publish() else {}
        self.assertEqual(record["build_environment"]["opengwasdb_commit"], "unavailable")
        self.assertIsNone(record["observed"]["n_associations"])
        self.assertIsNone(record["observed"]["n_top_hits"])

    def test_the_bundle_rows_change_only_in_the_scale_columns(self) -> None:
        self.build()
        before = self.bundle_rows()
        self.publish()
        after = self.bundle_rows()
        self.assertEqual(after["A2"], before["A2"])
        self.assertEqual(after["X1"], before["X1"])
        changed = {c: (before["A1"][c], after["A1"][c]) for c in before["A1"] if before["A1"][c] != after["A1"][c]}
        self.assertEqual(changed, {
            "stored_effect_scale": ("sd", "log_or"), "original_effect_scale": ("sd", "log_or"),
            "original_sd": ("2.5", ""), "original_sd_method": ("estimated_from_source_maf", "binary_trait"),
            "sample_size_kind": ("total", "case_control"), "n_cases": ("", "300"), "n_controls": ("", "700"),
        })
        self.assertEqual(list(table((self.root / "analyses.tsv").read_text())[0]), list(SCALE_BUNDLE_COLUMNS),
                         "the bundle's header is unchanged: it gains no original_sd_dispersion")

    def test_a_bundle_that_already_describes_the_rescaled_rows_is_published_as_it_stands(self) -> None:
        # Rows edited by hand before the run, or written by a run killed before its marker.
        self.build()
        rows = list(csv.DictReader(io.StringIO((self.root / "analyses.tsv").read_text()), delimiter="\t"))
        rows[0].update({k: v for k, v in A1_AFTER.items() if k in rows[0]})
        (self.root / "analyses.tsv").write_text(store_table(rows, SCALE_BUNDLE_COLUMNS), encoding="utf-8")
        edited = (self.root / "analyses.tsv").read_bytes()
        self.assertEqual(self.bundle_rows()["A1"]["n_cases"], "300", "the fixture edits A1's row")
        self.publish()
        self.assert_published()
        self.assertEqual((self.root / "analyses.tsv").read_bytes(), edited)

    def test_a_bundle_row_that_describes_neither_release_is_refused(self) -> None:
        self.build()
        rows = list(csv.DictReader(io.StringIO((self.root / "analyses.tsv").read_text()), delimiter="\t"))
        rows[0]["original_sd"] = "3.1"
        (self.root / "analyses.tsv").write_text(store_table(rows, SCALE_BUNDLE_COLUMNS), encoding="utf-8")
        self.bundle_before = (self.root / "analyses.tsv").read_bytes()
        self.refused("A1's original_sd")

    def test_the_route_reads_no_whole_store(self) -> None:
        # The fixture engine refuses `--content-digest`: a read of every byte fails the run.
        self.build()
        self.publish()
        self.assert_published()

    # -- seam 2: each refusal --

    def test_a_changed_column_outside_the_scale_columns_is_refused(self) -> None:
        rows = [store_row("A1", 0, **A1_AFTER, sample_size="1200"), store_row("A2", 1, **A2_STORE)]
        self.build(candidate_rows=rows)
        self.refused("A1's sample_size")

    def test_an_undeclared_analysis_whose_row_changed_is_refused(self) -> None:
        rows = [store_row("A1", 0, **A1_AFTER), store_row("A2", 1, **{**A2_STORE, "stored_effect_scale": "log_or"})]
        self.build(candidate_rows=rows)
        self.refused("A2's stored_effect_scale")

    def test_a_column_the_engine_does_not_write_appearing_in_the_header_is_refused(self) -> None:
        self.build(candidate_columns=(*STORE_COLUMNS, "original_sd_dispersion", "n_hits_5e6"))
        self.refused("n_hits_5e6")

    def test_an_analysis_the_record_names_and_the_table_does_not_is_refused(self) -> None:
        a2_line = {"analysis_id": "A2", "basis": "label_only", "factor": 1.0, "from": {**A2_STORE, "original_sd_dispersion": ""},
                   "to": {**A2_STORE, "original_sd_dispersion": "", "stored_effect_scale": "log_or"},
                   "source": "paper", "reason": "label", "opengwasdb_version": "0.44.0", "at": "2026-12-27T12:00:00+00:00"}
        base = {"analysis_id": "A1", "basis": "undo_sd", "factor": 2.5, "from": dict(A1_BEFORE), "to": dict(A1_AFTER),
                "source": "paper", "reason": REASON, "opengwasdb_version": "0.44.0", "at": "2026-12-27T12:00:00+00:00"}
        self.build(lines=[base, a2_line])
        self.refused("A2")

    def test_an_analysis_the_table_names_and_the_record_does_not_is_refused(self) -> None:
        rows = [{"analysis_id": "A1", "basis": "undo_sd", "stored_effect_scale": "log_or", "n_cases": "300",
                 "n_controls": "700", "source": "paper", "reason": REASON},
                {"analysis_id": "A2", "basis": "label_only", "stored_effect_scale": "sd", "n_cases": "",
                 "n_controls": "", "source": "paper", "reason": "label"}]
        self.build(table_rows=rows)
        self.refused("A2")

    def test_a_release_without_the_engines_record_is_refused(self) -> None:
        self.build(record=None)
        self.refused("provenance.effect_rescale")

    def test_a_record_that_is_not_the_engines_shape_is_refused(self) -> None:
        self.build(record={"command": "opengwasdb rescale-effects", "analyses": [{"analysis_id": "A1"}]})
        self.refused("effect_rescale")

    def test_a_table_that_differs_from_the_engines_record_is_refused(self) -> None:
        line = {"analysis_id": "A1", "basis": "undo_sd", "factor": 2.5, "from": dict(A1_BEFORE),
                "to": dict(A1_AFTER), "source": "paper", "reason": REASON, "opengwasdb_version": "0.44.0",
                "at": "2026-12-27T12:00:00+00:00"}
        for field, change in (("basis", {"basis": "linear_0_1"}), ("reason", {"reason": "another reason"}),
                              ("source", {"source": "estimated from SE"}),
                              ("stored_effect_scale", {"to": {**A1_AFTER, "stored_effect_scale": "log_hazard",
                                                              "original_effect_scale": "log_hazard"}}),
                              ("n_cases", {"to": {**A1_AFTER, "n_cases": "301"}})):
            with self.subTest(field=field):
                self.setUp()
                self.build(line={**line, **change})
                self.refused(field)

    # -- the engine's two other line shapes (engine ADR 0122, decisions 8-15): `linear_0_1` and `divide_sd`
    # measured from the Analysis's own SEs --

    def divide(self, *, line: dict[str, Any] | None = None, row: dict[str, str] | None = None,
               erratum: str = DIVIDE_ERRATUM, after: dict[str, str] | None = None) -> None:
        """A1 declared standardised and divided by the SD its SEs imply; each keyword breaks one thing."""
        self.A1_FROM = DIVIDE_BEFORE
        self.setUp()
        line = line if line is not None else DIVIDE_LINE
        self.build(line=line, table_rows=[row if row is not None else DIVIDE_ROW],
                   candidate_rows=[store_row("A1", 0, **(after or line["to"])), store_row("A2", 1, **A2_STORE)],
                   accept={"erratum": erratum})

    def test_a_divide_sd_correction_is_published_and_says_per_sd_estimated_from_the_studys_ses(self) -> None:
        self.divide()
        record = self.assert_published() if self.publish() else None
        rescaled = record["correction"]["rescaled"]
        self.assertEqual([(a["analysis_id"], a["basis"], a["factor"]) for a in rescaled], [("A1", "divide_sd", 2.5)])
        self.assertEqual(rescaled[0]["implied_sd"], IMPLIED, "the record keeps what the factor was measured from")
        self.assertEqual(rescaled[0]["source_unit"], UNIT)
        a1 = self.bundle_rows()["A1"]
        # The Catalog reads these cells: SD units, an SD estimated from the study's SEs, of a trait in its own unit.
        self.assertEqual((a1["stored_effect_scale"], a1["original_effect_scale"], a1["original_sd"],
                          a1["original_sd_method"]), ("sd", UNIT, "0.4", "estimated_from_source_maf"))
        self.assertIn("per SD, estimated from the study's SEs", record["correction"]["erratum"])

    def correct(self, *, line: dict[str, Any] | None = None, row: dict[str, str] | None = None,
                completion: dict[str, str] | None = None) -> None:
        """A1's SD estimated at the wrong N, corrected at each cell's own (`correct_sd`); each keyword breaks one.
        A panel line's release records the panel it was completed on (`completion`, PANEL by default)."""
        line = line if line is not None else CORRECT_LINE
        if self.A1_FROM != line["from"]:  # the bundle's row too, which setUp writes
            self.A1_FROM = dict(line["from"])
            self.setUp()
        panel = completion if completion is not None else PANEL
        self.build(line=line, table_rows=[row if row is not None else CORRECT_ROW],
                   candidate_rows=[store_row("A1", 0, **line["to"]), store_row("A2", 1, **A2_STORE)],
                   shared={"completion": panel} if "frequency_panel" in line else None)

    def test_a_correct_sd_correction_is_published_with_what_it_measured_and_the_evidence_it_was_given(self) -> None:
        for line, row in ((CORRECT_LINE, CORRECT_ROW), (TYPED_LINE, TYPED_ROW), (PANEL_LINE, PANEL_ROW)):
            with self.subTest(typed=row.get("n", ""), panel="frequency_panel" in line):
                self.setUp()
                self.correct(line=line, row=row)
                record = self.assert_published() if self.publish() else None
                rescaled = record["correction"]["rescaled"]
                self.assertEqual([(a["analysis_id"], a["basis"], a["factor"]) for a in rescaled],
                                 [("A1", "correct_sd", 2.5)])
                kept = {key: rescaled[0].get(key) for key in ("implied_sd", "implied_sd_at_sample_size",
                                                              "implied_sd_all_frequencies", "stored_n_evidence", "n",
                                                              "frequency_panel", "implied_sd_by_frequency")}
                self.assertEqual(kept, {key: line.get(key) for key in kept}, "the record keeps every measurement")
                a1 = self.bundle_rows()["A1"]
                self.assertEqual((a1["stored_effect_scale"], a1["original_sd"], a1["original_sd_method"]),
                                 ("sd", "1", line["from"]["original_sd_method"]))
        # A panel line names the panel the release was completed on, and no other.
        self.setUp()
        self.correct(line=PANEL_LINE, row=PANEL_ROW, completion={"ld_panel_id": "OGL-00013", "ancestry": "AFR"})
        self.refused("is not the panel the release was completed on")

    def undo(self, *, line: dict[str, Any] = UNDO_N_LINE, row: dict[str, str] = UNDO_N_ROW,
             after: dict[str, str] | None = None, before: dict[str, str] = A1_BEFORE, **build: Any) -> None:
        """A1's estimated SD undone (`undo_estimate`), beside the N its line records; each keyword breaks one."""
        columns = (*STORE_COLUMNS, "original_sd_dispersion", "completion_reference_n")
        held = [{**store_row("A1", 0, **before), **OLD_N}, {**store_row("A2", 1, **A2_STORE), **OLD_N}]
        self.build(line=line, table_rows=[row], parent_rows=held, parent_columns=columns, candidate_columns=columns,
                   candidate_rows=[after or {**held[0], **line["to"]}, held[1]], **build)

    def test_an_estimated_sd_undone_is_published_with_the_n_it_corrects_and_its_evidence(self) -> None:
        for line, row in ((UNDO_N_LINE, UNDO_N_ROW), (UNDO_LINE, UNDO_ROW), (ARGUED_LINE, ARGUED_ROW)):
            with self.subTest(row=sorted(row)):
                self.setUp()
                before = self.bundle_rows()["A1"]
                self.undo(line=line, row=row)
                record = self.assert_published() if self.publish() else None
                rescaled = record["correction"]["rescaled"]
                self.assertEqual([(a["analysis_id"], a["basis"], a["factor"]) for a in rescaled],
                                 [("A1", "undo_estimate", 2.5)])
                stated = ("implied_sd", "source_unit", "numeric_argument", "beyond_tolerance", "sample_size_evidence")
                self.assertEqual({k: rescaled[0].get(k) for k in stated}, {k: line.get(k) for k in stated})
                a1 = self.bundle_rows()["A1"]
                self.assertEqual((a1["stored_effect_scale"], a1["original_sd"], a1["original_sd_method"]),
                                 ("sd", "", "declared_standardised"))
                self.assertEqual(a1["sample_size"], "900" if line is UNDO_N_LINE else before["sample_size"])
                self.assertEqual({k for k in a1 if a1[k] != before[k]} - {"sample_size"},
                                 {"original_sd", "original_sd_method"}, "nothing else in the row moves")

    def test_a_known_trait_sd_is_published_with_its_evidence(self) -> None:
        # The fixture's cells move by 2.5: an SD of 2.5 undone, or a trait of SD 0.4 no build divided.
        raw = {**A1_BEFORE, "original_sd": "", "original_sd_dispersion": "", "original_sd_method": "declared_standardised"}
        said = {"trait_sd": "0.4", "trait_sd_evidence": "SD of ln HDL-C 0.4 in table S2"}
        raw_line = {**KNOWN_LINE, **said, "factor": 2.5, "from": raw, "to": {**KNOWN_AFTER, "original_sd": "0.4"}}
        for line, row, sd, method in ((raw_line, {**KNOWN_ROW, **said}, "0.4", "source_provided"),
                                      (RANKED_LINE, RANKED_ROW, "", "declared_standardised")):
            with self.subTest(trait_sd=row["trait_sd"]):
                self.setUp()
                self.undo(line=line, row=row, before=line["from"])
                path = self.root / "analyses.tsv"
                header, *rows = [r.split("\t") for r in path.read_text(encoding="utf-8").rstrip("\n").split("\n")]
                for held in rows:
                    if held[header.index("analysis_id")] == "A1":
                        for column in ("original_sd", "original_sd_method"):
                            held[header.index(column)] = line["from"][column]
                path.write_text("\n".join("\t".join(r) for r in (header, *rows)) + "\n", encoding="utf-8")
                record = self.assert_published() if self.publish() else None
                stated = record["correction"]["rescaled"][0]
                self.assertEqual({k: stated.get(k) for k in KNOWN}, {k: line[k] for k in KNOWN})
                a1 = self.bundle_rows()["A1"]
                self.assertEqual((a1["stored_effect_scale"], a1["original_sd"], a1["original_sd_method"]),
                                 ("sd", sd, method))

    def test_a_known_sd_line_not_as_the_engine_writes_it_is_refused(self) -> None:
        from ogstores import correction_review
        problems = correction_review._rescale_line_problems
        never_divided = {**A1_BEFORE, "original_sd": "", "original_sd_method": "declared_standardised"}
        for good in (KNOWN_LINE, RANKED_LINE, {**KNOWN_LINE, "factor": 1 / 12.5, "from": never_divided}):
            self.assertEqual(problems(good), [])
        cases = {
            "known_sd needs": [{k: v for k, v in KNOWN_LINE.items() if k != "trait_sd_evidence"},
                               {**KNOWN_LINE, "implied_sd": dict(OWN_N)}],
            "are stated for known_sd only": [{**ONLY_N_LINE, **KNOWN}],
            "not the text its table stated": [{**KNOWN_LINE, "trait_sd": 12.5}, {**RANKED_LINE, "trait_sd_evidence": " "}],
            "is no SD": [{**KNOWN_LINE, "trait_sd": bad} for bad in ("0", "12.50", "-1", "1e1")],
            "does not state its trait_sd": [{**KNOWN_LINE, "trait_sd_evidence": "an SD of 112.5 or 12.55"}],
            "whose source gave no SD": [
                {**KNOWN_LINE, "from": {**A1_BEFORE, "original_sd_method": "source_provided"}},
                {**KNOWN_LINE, "from": {**A1_BEFORE, "stored_effect_scale": "log_or"}}],
            "known_sd's factor": [{**KNOWN_LINE, "factor": 2.5}],
            "known_sd records original_sd ": [{**KNOWN_LINE, "to": {**KNOWN_AFTER, "original_sd": "12"}}],
            "known_sd records original_sd_method": [{**RANKED_LINE, "to": {**UNDO_AFTER, "original_sd_method":
                                                                           "source_provided"}}],
            "known_sd keeps n_cases": [{**KNOWN_LINE, "to": {**KNOWN_AFTER, "n_cases": "5"}}],
        }
        for reason, broken in cases.items():
            for line in broken:
                with self.subTest(reason=reason):
                    self.assertIn(reason, "; ".join(problems(line)))
        full = dict.fromkeys(correction_review.RESCALE_OPTIONAL_COLUMNS, "")
        for change in ({}, {"trait_sd": "12"}, {"trait_sd_evidence": "table S3"}):
            found = correction_review.rescale_record_errors([KNOWN_LINE], {"A1": {**full, **KNOWN_ROW, **change}})
            self.assertEqual(len(found), len(change), found)

    def test_a_sample_size_the_record_does_not_correct_so_is_refused(self) -> None:
        held = {**store_row("A1", 0, **A1_BEFORE), **UNDO_N_LINE["to"]}
        self.undo(after={**held, "sample_size": "901"})
        self.refused("sample_size is '901' in the candidate, not '900'")
        self.setUp()
        self.undo(line=UNDO_LINE, row=UNDO_ROW, after={**held, "sample_size": "900"})
        self.refused("sample_size is '900' in the candidate, not '1000'")

    def test_an_undone_line_and_its_table_that_disagree_are_refused(self) -> None:
        from ogstores import correction_review
        full = dict.fromkeys(correction_review.RESCALE_OPTIONAL_COLUMNS, "")
        self.assertEqual(correction_review.rescale_record_errors([UNDO_N_LINE], {"A1": {**full, **UNDO_N_ROW}}), [])
        kind = {**UNDO_N_LINE, "to": {**UNDO_N_LINE["to"], "sample_size_kind": "effective"}}
        self.assertEqual(len(correction_review.rescale_record_errors([kind], {"A1": {**full, **UNDO_N_ROW}})), 1,
                         "a kind the table does not state is not changed")
        for line, change in ((UNDO_N_LINE, {"sd_to_undo": "2.4"}), (UNDO_N_LINE, {"sample_size": "901"}),
                             (UNDO_N_LINE, {"sample_size": ""}), (UNDO_N_LINE, {"sample_size_evidence": "n is 900"}),
                             (UNDO_N_LINE, {"sample_size_kind": "effective"}), (UNDO_N_LINE, {"follows": "2026"}),
                             (UNDO_N_LINE, {"source_unit": "z"}), (UNDO_N_LINE, {"beyond_tolerance": "a trio model"}),
                             (UNDO_N_LINE, {"numeric_argument": "2.5 fits none"}),
                             (ONLY_N_LINE, {"basis": "sample_size_only", "source_unit": ""})):
            with self.subTest(change=change):
                found = correction_review.rescale_record_errors([line], {"A1": {**full, **UNDO_N_ROW, **change}})
                self.assertEqual(len(found), 1, found)
                self.assertIn(next(iter(change)) if line is UNDO_N_LINE else "sd_to_undo", found[0])

    def test_an_undone_or_n_only_line_not_as_the_engine_writes_it_is_refused(self) -> None:
        from ogstores import correction_review

        def lines(*new: dict[str, Any], held: tuple[dict[str, Any], ...] = ()) -> list[Any]:
            def info(found: tuple[dict[str, Any], ...]) -> dict[str, Any]:
                return {"provenance": {"effect_rescale": {"command": "opengwasdb rescale-effects",
                                                          "analyses": list(found)}}}
            return correction_review.rescale_lines(info((*held, *new)), info(held))

        for good in (UNDO_LINE, UNDO_N_LINE, ARGUED_LINE, ONLY_N_LINE):
            self.assertEqual(lines(good), [good])
        cases = {
            "undo_estimate needs": [{k: v for k, v in UNDO_LINE.items() if k != "implied_sd"},
                                    {**UNDO_LINE, "numeric_argument": "2.5 fits none"},
                                    {k: v for k, v in UNDO_LINE.items() if k != "source_unit"}],
            "are stated for undo_estimate only": [{**ONLY_N_LINE, "beyond_tolerance": "a trio model"}],
            "implied_sd is not": [{**UNDO_LINE, "implied_sd": dict(IMPLIED)}],
            "not the text its table stated": [{**ARGUED_LINE, "numeric_argument": " "}, {**UNDO_LINE, "source_unit": 3}],
            "is not the original_sd": [{**UNDO_LINE, "factor": 2.4},
                                       {**UNDO_LINE, "from": {**A1_BEFORE, "original_sd": ""}}],
            "undoes an SD a build estimated": [
                {**UNDO_LINE, "from": {**A1_BEFORE, "original_sd_method": "source_provided"}},
                {**UNDO_LINE, "from": {**A1_BEFORE, "stored_effect_scale": "log_or"}}],
            "undo_estimate records original_sd": [{**UNDO_LINE, "to": {**UNDO_AFTER, "original_sd": "1"}}],
            "undo_estimate keeps n_cases": [{**UNDO_LINE, "to": {**UNDO_AFTER, "n_cases": "5"}}],
            "exactly where it states its sample_size_evidence": [
                {**UNDO_LINE, "sample_size_evidence": N_EVIDENCE},
                {k: v for k, v in UNDO_N_LINE.items() if k != "sample_size_evidence"}],
            "hold different columns": [{**UNDO_N_LINE, "from": dict(A1_BEFORE)}],
            "is not a whole number of people": [{**UNDO_N_LINE, "to": {**UNDO_N_LINE["to"], "sample_size": "9e2"}}],
            "completion_reference_n '1000' is not": [
                {**UNDO_N_LINE, "to": {**UNDO_N_LINE["to"], "completion_reference_n": "1000"}}],
            "a sample_size_only correction has factor 1": [{**ONLY_N_LINE, "factor": 2.5}],
            "sample_size_only keeps original_sd": [{**ONLY_N_LINE, "to": {**ONLY_N_LINE["to"], "original_sd": ""}}],
            "sample_size_only records no sample_size": [
                {**{k: v for k, v in ONLY_N_LINE.items() if k != "sample_size_evidence"},
                 "from": dict(A1_BEFORE), "to": dict(A1_BEFORE)}],
        }
        for reason, broken in cases.items():
            for line in broken:
                with self.subTest(reason=reason), self.assertRaises(correction_review.CorrectionReviewRefused) as caught:
                    lines(line)
                self.assertIn(reason, str(caught.exception))
        # A second rescale starts from what the first wrote and names it; a line that moves no cell names none.
        second = {**UNDO_LINE, "factor": 1.0, "from": dict(CORRECT_AFTER), "at": "2026-12-31T12:00:00+00:00"}
        follows = {**second, "follows": CORRECT_LINE["at"]}
        self.assertEqual(lines(follows, held=(CORRECT_LINE,)), [follows])
        only_n = {**ONLY_N_LINE, "from": {**CORRECT_AFTER, **OLD_N}, "to": {**CORRECT_AFTER, **NEW_N}}
        self.assertEqual(lines(only_n, held=(CORRECT_LINE,)), [only_n])
        for reason, line, held in (
                ("its line follows None", second, (CORRECT_LINE,)),
                ("its line follows '2026-12-01", {**follows, "follows": "2026-12-01T00:00:00+00:00"}, (CORRECT_LINE,)),
                ("its line follows", follows, ()),
                ("its line follows", {**only_n, "follows": CORRECT_LINE["at"]}, (CORRECT_LINE,)),
                ("does not start from what the line before it wrote: ['original_sd', 'original_sd_dispersion']",
                 {**UNDO_LINE, "follows": CORRECT_LINE["at"]}, (CORRECT_LINE,))):
            with self.subTest(reason=reason), self.assertRaises(correction_review.CorrectionReviewRefused) as caught:
                lines(line, held=held)
            self.assertIn(reason, str(caught.exception))

    def label(self, line: dict[str, Any], row: dict[str, str], *, after: dict[str, str] | None = None,
              columns: tuple[str, ...] = LABELS, **build: Any) -> None:
        """A1's effect labels set beside its line's scale, on a Store that had none; each keyword breaks one."""
        held = (*STORE_COLUMNS, "original_sd_dispersion")
        rows = [{**store_row("A1", 0, **A1_BEFORE), **line["to"], **(after or {})}, store_row("A2", 1, **A2_STORE)]
        self.build(line=line, table_rows=[row], parent_columns=held, candidate_columns=(*held, *columns),
                   candidate_rows=rows, **build)

    def test_effect_labels_are_published_and_leave_the_bundle_s_header_as_it_was(self) -> None:
        before = self.bundle_rows()["A1"]
        still = {"cells": PARENT_CELLS, "overflow": PARENT_OVERFLOW, "top_hits": PARENT_TOP_HITS,
                 "subset": PARENT_SUBSET}
        # Beside a rescale too. One to `source_units` waits for a pinned engine whose bundle check knows the scale.
        logged = {**LABELS_LINE, "basis": "undo_sd", "factor": 2.5, "to": {**A1_AFTER, **BY_SMOKING}}
        logged_row = {**LABELS_ROW, "basis": "undo_sd", "stored_effect_scale": "log_or", "n_cases": "300",
                      "n_controls": "700"}
        for line, row, build in ((LABELS_LINE, LABELS_ROW, still), (logged, logged_row, {})):
            with self.subTest(basis=line["basis"]):
                self.setUp()
                self.label(line, row, **build)
                self.publish()
                rescaled = self.assert_published()["correction"]["rescaled"][0]
                self.assertEqual({k: rescaled["to"][k] for k in LABELS}, {k: line["to"][k] for k in LABELS})
                after = self.bundle_rows()["A1"]
                self.assertEqual(list(after), list(before), "the labels stay the Store's and the record's")
                self.assertEqual(after["stored_effect_scale"], line["to"]["stored_effect_scale"])

    def test_labels_the_record_does_not_set_so_are_refused(self) -> None:
        self.label(UNITS_LINE, UNITS_ROW, after={"effect_unit": "cm"})
        self.refused("A1's effect_unit is 'cm' in the candidate, not 'mmHg'")
        self.setUp()
        self.label(UNITS_LINE, UNITS_ROW, columns=tuple(reversed(LABELS)))
        self.refused("header is not its parent's")
        self.setUp()
        self.label(UNCOUNTED_LINE, UNCOUNTED_ROW)
        self.refused("header is not its parent's")

    def test_a_labelling_line_and_its_table_that_disagree_are_refused(self) -> None:
        full = dict.fromkeys(correction_review.RESCALE_OPTIONAL_COLUMNS, "")

        def errors(line: dict[str, Any], row: dict[str, str]) -> list[str]:
            return correction_review.rescale_record_errors([line], {"A1": {**full, **row}})

        for line, row in ((LABELS_LINE, LABELS_ROW), (UNITS_LINE, UNITS_ROW), (UNCOUNTED_LINE, UNCOUNTED_ROW)):
            self.assertEqual(errors(line, row), [])
        # A blank label is the one the release held, and one nobody stated is not written.
        held = {**LABELS_LINE, "from": {**A1_BEFORE, **MMHG}, "to": {**A1_BEFORE, **BY_SMOKING, **{"effect_unit": "mmHg"}}}
        self.assertEqual(errors(held, LABELS_ROW), [])
        blank = {**UNCOUNTED_LINE, "from": {**A1_BEFORE, **NO_LABELS}, "to": {**UNCOUNTED_AFTER, **NO_LABELS}}
        for line, row, field in (
                (LABELS_LINE, {**LABELS_ROW, "effect_type": "main"}, "effect_type"),
                (LABELS_LINE, {**LABELS_ROW, "effect_unit": "mmHg"}, "effect_unit"),
                (LABELS_LINE, {**LABELS_ROW, **NO_LABELS}, "effect_type"),
                (UNITS_LINE, {**UNITS_ROW, "effect_unit": ""}, "effect_unit"),
                (blank, UNCOUNTED_ROW, "effect labels"),
                (UNCOUNTED_LINE, {**UNCOUNTED_ROW, "effect_unit": "mmHg"}, "effect_unit"),
                (UNCOUNTED_LINE, {**UNCOUNTED_ROW, "n_controls": "700"}, "n_controls"),
                (UNITS_LINE, {**UNITS_ROW, "n_cases": "unknown", "n_controls": "unknown"}, "n_cases")):
            with self.subTest(field=field, row=row):
                self.assertTrue(any(f"has {field} " in e for e in errors(line, row)), errors(line, row))

    def test_a_labelling_line_not_as_the_engine_writes_it_is_refused(self) -> None:
        def lines(line: dict[str, Any]) -> list[Any]:
            record = {"effect_rescale": {"command": "opengwasdb rescale-effects", "analyses": [line]}}
            return correction_review.rescale_lines({"provenance": record}, {"provenance": {}})

        with_n = {**LABELS_LINE, "from": {**LABELS_LINE["from"], **OLD_N}, "to": {**LABELS_LINE["to"], **NEW_N},
                  "sample_size_evidence": N_EVIDENCE}
        for good in (LABELS_LINE, UNITS_LINE, UNCOUNTED_LINE, with_n):
            self.assertEqual(lines(good), [good])
        short = [{k: v for k, v in LABELS_LINE[side].items() if k != "effect_derivation"} for side in ("from", "to")]
        cases = {
            "a labels_only correction has factor 1": {**LABELS_LINE, "factor": 2.5},
            "labels_only keeps original_sd": {**LABELS_LINE, "to": {**LABELS_LINE["to"], "original_sd": ""}},
            "labels_only sets effect labels": {**LABELS_LINE, "from": dict(A1_BEFORE), "to": dict(A1_BEFORE)},
            "a line that gives source_units sets effect labels": {
                **UNITS_LINE, "from": dict(A1_BEFORE), "to": dict(UNITS_AFTER)},
            "its effect_unit names none": {**UNITS_LINE, "to": {**UNITS_AFTER, **NO_LABELS}},
            "sample_size_only sets no effect label": {**with_n, "basis": "sample_size_only"},
            "its effect_type is None, not text": {**LABELS_LINE, "to": {**LABELS_LINE["to"], "effect_type": None}},
            "is not the scale columns": {**LABELS_LINE, "from": short[0], "to": short[1]},
            "hold different columns": {**LABELS_LINE, "from": dict(A1_BEFORE)},
        }
        for reason, line in cases.items():
            with self.subTest(reason=reason), self.assertRaises(correction_review.CorrectionReviewRefused) as caught:
                lines(line)
            self.assertIn(reason, str(caught.exception))

    def test_a_table_names_its_optional_columns_in_any_order_each_once(self) -> None:
        import hashlib
        path = self.scratch / "table.tsv"

        def read(header: list[str], cells: list[str]) -> dict[str, dict[str, str]]:
            path.write_text("\t".join(header) + "\n" + "\t".join(cells) + "\n", encoding="utf-8")
            return correction_review.rescale_table(correction_review.File(path, hashlib.sha256(path.read_bytes()).hexdigest()))

        names = list(reversed(UNDO_N_ROW))
        rows = read(names, [UNDO_N_ROW[n] for n in names])
        self.assertEqual({k: v for k, v in rows["A1"].items() if v}, {k: v for k, v in UNDO_N_ROW.items() if v})
        for header, cells in (([n for n in names if n != "basis"], [UNDO_N_ROW[n] for n in names if n != "basis"]),
                              ([*names, "note"], [*(UNDO_N_ROW[n] for n in names), "x"]),
                              ([*names, "source_unit"], [*(UNDO_N_ROW[n] for n in names), "x"])):
            with self.subTest(header=header), self.assertRaises(correction_review.CorrectionReviewRefused) as caught:
                read(header, cells)
            self.assertIn("each once", str(caught.exception))
        with self.assertRaises(correction_review.CorrectionReviewRefused) as caught:
            read(names, [*(UNDO_N_ROW[n] for n in names), "x"])
        self.assertIn("more cells than columns", str(caught.exception))

    def test_a_linear_0_1_line_with_the_implied_sd_its_guard_read_is_accepted(self) -> None:
        from ogstores import correction_review
        line = {**DIVIDE_LINE, "basis": "linear_0_1", "factor": 70.5, "to": dict(A1_AFTER)}
        del line["source_unit"]
        parent: dict[str, Any] = {"provenance": {}}
        candidate = {"provenance": {"effect_rescale": {"command": "opengwasdb rescale-effects", "analyses": [line]}}}
        self.assertEqual(correction_review.rescale_lines(candidate, parent), [line])

    def test_a_line_in_no_shape_the_engine_writes_is_refused_for_its_own_reason(self) -> None:
        from ogstores import correction_review
        bare = {k: v for k, v in DIVIDE_LINE.items() if k not in ("implied_sd", "source_unit")}
        linear = {**bare, "basis": "linear_0_1", "to": dict(A1_AFTER)}
        cases = {
            "divide_sd needs implied_sd and source_unit": [
                bare, {**bare, "implied_sd": dict(IMPLIED)}, {**bare, "source_unit": UNIT}],
            "implied_sd is stated for": [{**bare, "basis": "undo_sd", "implied_sd": dict(IMPLIED)}],
            "source_unit is stated for divide_sd and undo_estimate only": [{**linear, "implied_sd": dict(IMPLIED), "source_unit": UNIT}],
            "implied_sd.sd": [{**DIVIDE_LINE, "implied_sd": {**IMPLIED, "sd": bad}}
                              for bad in (0.0, -0.4, float("inf"), float("nan"), True, "0.4")],
            "implied_sd.dispersion": [{**DIVIDE_LINE, "implied_sd": {**IMPLIED, "dispersion": bad}}
                                      for bad in (-0.1, float("inf"), float("nan"), None)],
            "implied_sd.cells": [{**DIVIDE_LINE, "implied_sd": {**IMPLIED, "cells": bad}}
                                 for bad in (99, 0, 20000.0, True, "20000")],
            "implied_sd is not": [{**DIVIDE_LINE, "implied_sd": {**IMPLIED, "median": 0.4}}, {**DIVIDE_LINE, "implied_sd": 0.4}],
            "says the trait was standardised": [{**DIVIDE_LINE, "source_unit": unit, "to": {**DIVIDE_AFTER,
                                                                                           "original_effect_scale": unit}}
                                                for unit in ("SD units", "sd", "standard deviations", "z-score",
                                                             "rank-normalised", "inverse normal", "standardised score")],
            "source_unit is": [{**DIVIDE_LINE, "source_unit": unit} for unit in ("", None, 3)],
            # correct_sd (engine ADR 0122, decisions 21-27): every measurement, its N and floor, and the evidence.
            "correct_sd needs": [{k: v for k, v in CORRECT_LINE.items() if k != key}
                                 for key in ("implied_sd_at_sample_size", "implied_sd_all_frequencies",
                                             "stored_n_evidence")],
            "are stated for correct_sd only": [{**bare, "basis": "undo_sd", "stored_n_evidence": EVIDENCE},
                                               {**bare, "basis": "undo_sd", "n": "5000"}],
            "implied_sd is not": [{**CORRECT_LINE, "implied_sd": dict(IMPLIED)},
                                  {**CORRECT_LINE, "implied_sd": {**IMPLIED, "n": dict(STORED_N)}}],
            "implied_sd.n": [{**CORRECT_LINE, "implied_sd": {**CORRECT_LINE["implied_sd"], "n": bad}}
                             for bad in ({"min": 1842, "median": 4169, "max": 4180},
                                         {"min": 4180, "median": 4169.0, "max": 1842}, {"min": 0, "median": 1.0, "max": 1},
                                         {"median": 4169.0}, 4169)],
            "implied_sd.maf_min": [{**CORRECT_LINE, "implied_sd": {**CORRECT_LINE["implied_sd"], "maf_min": bad}}
                                   for bad in (0.0, 0.6, 1, "0.1", None)],
            "implied_sd_at_sample_size": [{**CORRECT_LINE, "implied_sd_at_sample_size": bad}
                                          for bad in ({**IMPLIED, "cells": 99}, {**IMPLIED, "n": dict(STORED_N)})],
            "implied_sd_all_frequencies": [{**CORRECT_LINE, "implied_sd_all_frequencies": bad}
                                           for bad in (dict(IMPLIED), {**IMPLIED, "cells": 19999, "n": dict(STORED_N)})],
            "stored_n_evidence is": [{**CORRECT_LINE, "stored_n_evidence": bad} for bad in ("", " ", None, 3)],
            "is not a whole number of people": [{**TYPED_LINE, "n": bad} for bad in ("5,000", "05000", "0", 5000)],
            "is not the one N its measurements used": [
                {**TYPED_LINE, "n": "4999"}, {**CORRECT_LINE, "n": "5000"},
                {**TYPED_LINE, "implied_sd_all_frequencies": CORRECT_LINE["implied_sd_all_frequencies"]}],
            # A panel's frequencies (decision 28): the panel and the bands together, each band flat within the limit.
            "together where its frequencies are a panel's": [
                {k: v for k, v in PANEL_LINE.items() if k != key} for key in ("frequency_panel",
                                                                             "implied_sd_by_frequency")],
            "frequency_panel is not": [{**PANEL_LINE, "frequency_panel": bad}
                                       for bad in ({"ld_panel_id": "OGL-00007"}, {**PANEL, "ancestry": ""}, "OGL-00007")],
            "does not name EUR": [{**PANEL_LINE, "stored_n_evidence": EVIDENCE + "; OGL-00007's frequencies"}],
            "implied_sd_by_frequency is not": [{**PANEL_LINE, "implied_sd_by_frequency": BANDS["bands"]}],
            "implied_sd_by_frequency.bands is not": [
                {**PANEL_LINE, "implied_sd_by_frequency": {**BANDS, "bands": BANDS["bands"][1:]}}],
            "implied_sd_by_frequency.within": [{**PANEL_LINE, "implied_sd_by_frequency": {**BANDS, "within": bad}}
                                               for bad in (0.0, 1.0, "0.02", 2)],
            "implied_sd_by_frequency 0.1-0.2": [
                {**PANEL_LINE, "implied_sd_by_frequency": {**BANDS, "bands": [band, *BANDS["bands"][1:]]}}
                for band in ({**BANDS["bands"][0], "maf_min": 0.05}, {**BANDS["bands"][0], "cells": 99},
                             {k: v for k, v in BANDS["bands"][0].items() if k != "n"})],
            "holds 20001 cells": [{**PANEL_LINE, "implied_sd_by_frequency": {**BANDS, "bands": [
                {**BANDS["bands"][0], "cells": 8001}, *BANDS["bands"][1:]]}}],
            "is not within 2% of": [{**PANEL_LINE, "implied_sd_by_frequency": {**BANDS, "bands": [
                {**BANDS["bands"][0], "sd": 0.41}, *BANDS["bands"][1:]]}}],
        }
        for reason, lines in cases.items():
            for line in lines:
                with self.subTest(reason=reason, line=line.get("implied_sd"), unit=line.get("source_unit")):
                    candidate = {"provenance": {"effect_rescale": {"command": "opengwasdb rescale-effects",
                                                                   "analyses": [line]}}}
                    with self.assertRaises(correction_review.CorrectionReviewRefused) as caught:
                        correction_review.rescale_lines(candidate, {"provenance": {}})
                    self.assertIn(reason, str(caught.exception))

    def test_a_divide_sd_line_that_reads_as_the_traits_own_sd_is_refused(self) -> None:
        from ogstores import correction_review
        cases = {
            "original_sd_method": {"to": {**DIVIDE_AFTER, "original_sd_method": "source_provided"}},
            "stored_effect_scale": {"to": {**DIVIDE_AFTER, "stored_effect_scale": "log_or"}},
            "original_effect_scale": {"to": {**DIVIDE_AFTER, "original_effect_scale": "sd"}},
            "original_sd": {"to": {**DIVIDE_AFTER, "original_sd": "0.41"}},
            "factor": {"factor": 2.4},
        }
        # A correct_sd line's columns are a build's at each variant's own N: only the SD and its dispersion move.
        corrected = {
            "correct_sd changes only": {"to": {**CORRECT_AFTER, "sample_size_kind": "case_control"}},
            "correct_sd corrects an SD estimated from the source's frequencies": {
                "from": {**A1_BEFORE, "original_sd_method": "source_provided"},
                "to": {**CORRECT_AFTER, "original_sd_method": "source_provided"}},
            "records original_sd '1'": {"to": {**CORRECT_AFTER, "original_sd": "1.1"}},
            "correct_sd's factor": {"factor": 2.6},
            "original_sd_dispersion": {"to": {**CORRECT_AFTER, "original_sd_dispersion": "0.0005"}},
            "no SD it was divided by": {"from": {**A1_BEFORE, "original_sd": "n/a"}},
        }
        cases |= {field: {**change, "_line": CORRECT_LINE} for field, change in corrected.items()}
        # A panel line's SD was estimated from the panel's frequencies, and its tier stands; and only a panel line's.
        cases |= {
            "corrects an SD estimated from a panel's frequencies": {"_line": PANEL_LINE, "from": dict(A1_BEFORE),
                                                                    "to": dict(CORRECT_AFTER)},
            "corrects an SD estimated from the source's frequencies ('estimated_from_source_maf')": {
                "_line": CORRECT_LINE, "from": dict(PANEL_BEFORE), "to": PANEL_LINE["to"]},
            "its original_sd_method goes from": {"_line": PANEL_LINE, "to": dict(CORRECT_AFTER)},
        }
        for field, change in cases.items():
            with self.subTest(field=field):
                base = change.pop("_line", DIVIDE_LINE)
                candidate = {"provenance": {"effect_rescale": {"command": "opengwasdb rescale-effects",
                                                               "analyses": [{**base, **change}]}}}
                with self.assertRaises(correction_review.CorrectionReviewRefused) as caught:
                    correction_review.rescale_lines(candidate, {"provenance": {}})
                self.assertIn(field, str(caught.exception))

    def test_a_divide_sd_table_and_record_that_disagree_on_the_unit_are_refused(self) -> None:
        self.divide(row={**DIVIDE_ROW, "source_unit": "days per week"})
        self.refused("source_unit")
        # As a correct_sd table and record must agree on the evidence it states and the N it types.
        for row, line, field in ((CORRECT_ROW | {"stored_n_evidence": "n is 4,180"}, CORRECT_LINE, "stored_n_evidence"),
                                 (TYPED_ROW | {"n": "10000"}, TYPED_LINE, "the engine's record has n '5000'"),
                                 (CORRECT_ROW, TYPED_LINE, "the engine's record has n '5000'"),
                                 (TYPED_ROW, CORRECT_LINE, "the accepted table '5000'")):
            with self.subTest(field=field):
                self.setUp()
                self.correct(line=line, row=row)
                self.refused(field)

    def test_a_divide_sd_erratum_that_does_not_say_per_sd_estimated_from_the_studys_ses_is_refused(self) -> None:
        for erratum in ("A1 is now in SD units.", "A1 is now per SD, estimated from the study's SEs: the trait's own SD.",
                        "A1 is not mislabelled; it is now per SD, estimated from the study's SEs, the trait's own SD."):
            with self.subTest(erratum=erratum):
                self.divide(erratum=erratum)
                self.refused("per SD, estimated from the study's SEs")

    def test_a_divide_sd_erratum_may_say_it_is_not_the_traits_own_sd(self) -> None:
        for erratum in ("A1 is now per SD, estimated from the study's SEs; this is not the trait's own SD.",
                        "A1 is now per SD, estimated from the study's SEs, never the trait's own standard deviation.",
                        "A1 is now per SD, estimated from the study's SEs, rather than the trait's own SD."):
            with self.subTest(erratum=erratum):
                self.divide(erratum=erratum)
                self.assertTrue(self.publish())
                self.assert_published()

    def test_a_table_that_is_not_the_accepted_one_is_refused(self) -> None:
        self.build()
        self.table.write_text(self.table.read_text().replace("paper", "papers"), encoding="utf-8")
        self.refused("not the file accepted")

    def test_a_table_outside_the_bundle_is_refused(self) -> None:
        self.build(accept={"table": {"path": "/elsewhere/table.tsv", "sha256": "0" * 64}})
        self.refused("the bundle")

    def test_a_live_store_that_is_not_the_accepted_parent_is_refused(self) -> None:
        self.build(accept={"parent": {"release_id": "OGS-00091-other", "fingerprint": {
            "algorithm": "fixture-fingerprint-v1", "n_files": 4, "sha256": "f" * 64}}})
        self.refused("live Store")

    def test_a_release_rescaled_from_another_parent_is_refused(self) -> None:
        self.build(entry={"source_release_id": "OGS-00091-elsewhere"})
        self.refused("OGS-00091-elsewhere")

    def test_a_rescale_mixed_with_an_increments_adds_or_drops_is_refused(self) -> None:
        for change in ({"added": ["B1"]}, {"dropped": ["A2"]}, {"increment_release_id": "OGS-00091-i1"}):
            with self.subTest(change=change):
                self.setUp()
                self.build(entry=change)
                self.refused("stands alone")

    def test_a_rescale_after_another_unaccepted_change_is_refused(self) -> None:
        repair = {"tool": "opengwasdb repair-sample-sizes", "source_release_id": PARENT_ID, "added": [],
                  "dropped": [], "n_analyses_before": 2, "n_analyses_after": 2}
        self.build(extra_entries=[repair])
        self.refused("lineage")

    def test_a_rescale_carrying_another_outcomes_provenance_is_refused(self) -> None:
        self.build(provenance={"sample_size_repair": {"flagged": ["A2"]}})
        self.refused("sample_size_repair")

    def test_a_declared_cell_that_is_not_its_parents_times_the_factor_is_refused(self) -> None:
        cells = [(0, 0, 4.0, 0.25, 0.3), *RESCALED_CELLS[1:]]
        self.build(cells=cells)
        self.refused("read-back")

    def test_exchanged_factors_on_a_residual_se_plane_are_refused(self) -> None:
        # OGS-00009's ukb-b-588 and ukb-b-1998 divide by factors 0.086% apart, inside 2**-10: on a residual
        # plane, where the rescale moves only each intercept, the engine holds every SE to its factor within
        # 5e-7, and so does the read-back.
        import numpy as np

        from ogstores import correction_review
        factors = np.array([1.1476444597463706, 1.1486331265793706])
        parent = {"variant_index": np.array([0, 0]), "analysis_index": np.array([0, 1]),
                  "z": np.array([3.0, -2.0]), "eaf": np.array([0.3, 0.3]), "se": np.array([0.01, 0.02])}
        parent["beta"] = parent["z"] * parent["se"]

        def candidate(applied: Any, wobble: float = 0.0) -> dict[str, Any]:
            se = (parent["se"] * applied).astype(np.float32).astype(np.float64) * (1 + wobble)
            return {**parent, "se": se, "beta": parent["z"] * se}

        residual = correction_review.read_back_rtol({"data.zarr/se_coefficients/c/0/0": (8, 0)})
        self.assertLessEqual(residual, 1e-6)
        self.assertEqual(correction_review.read_back_rtol({"data.zarr/se/c/0/0": (8, 0)}),
                         correction_review.READ_BACK_RTOL, "a float16 plane keeps its bound")
        exchanged = candidate(factors[::-1])
        self.assertEqual(correction_review._compare(parent, exchanged, factors, ["a", "b"], "w").problems, [],
                         "2**-10 cannot tell the two factors apart")
        self.assertEqual(len(correction_review._compare(parent, exchanged, factors, ["a", "b"], "w",
                                                        rtol=residual).problems), 2)
        # The full OGS-00009 rescale came within 3.5e-7 of the parent's times the factor.
        self.assertEqual(correction_review._compare(parent, candidate(factors, 3.5e-7), factors, ["a", "b"], "w",
                                                    rtol=residual).problems, [])

    def test_an_undeclared_cell_that_moved_is_refused(self) -> None:
        cells = [RESCALED_CELLS[0], (0, 1, -2.0, 0.5, 0.3), *RESCALED_CELLS[2:]]
        self.build(cells=cells)
        self.refused("read-back")

    def test_a_read_back_with_no_compared_cell_of_a_declared_analysis_is_refused_by_name(self) -> None:
        # Every probe holds only A2's cells: the sample says nothing of A1's rescale.
        only_a2 = {name: [c for c in cells if c[1] == 1] for name, cells in (
            ("cells", RESCALED_CELLS), ("parent_cells", PARENT_CELLS), ("overflow", RESCALED_OVERFLOW),
            ("parent_overflow", PARENT_OVERFLOW), ("top_hits", RESCALED_TOP_HITS),
            ("parent_top_hits", PARENT_TOP_HITS), ("subset", RESCALED_SUBSET), ("parent_subset", PARENT_SUBSET))}
        self.assertTrue(all(c[1] == 1 for cells in only_a2.values() for c in cells))
        self.build(**only_a2)
        self.refused("no compared cell of the declared ['A1']")

    def test_the_read_back_covers_each_stored_copy_of_the_se(self) -> None:
        def without_a1(cells: list[tuple[int, int, float, float, float]]) -> list[tuple[int, int, float, float, float]]:
            return [c for c in cells if c[0:2] != (0, 0) and c[1] != 0]

        cases = {
            # Without A1's plane cells its tier rows would copy nothing, a refusal of its own: take those too.
            "the Dense plane": {"cells": without_a1(RESCALED_CELLS), "parent_cells": without_a1(PARENT_CELLS),
                                "top_hits": without_a1(RESCALED_TOP_HITS), "parent_top_hits": without_a1(PARENT_TOP_HITS)},
            # The Overflow holds A1's cells (its offsets say so), but no window reaches one.
            "the Overflow": {"overflow": without_a1(RESCALED_OVERFLOW), "parent_overflow": without_a1(PARENT_OVERFLOW),
                             "overflow_counts": (1, 1)},
        }
        for copy, breaks in cases.items():
            with self.subTest(copy=copy):
                self.build(**breaks)
                self.refused(f"no compared cell of a declared Analysis in {copy}")
        with self.subTest(copy="the subset"):
            # The subset's copy of A1 was not rescaled: the regional answer cannot show it.
            self.build(subset=PARENT_SUBSET)
            self.refused("Indexed Variant Subset hm3")

    def test_a_dense_only_analysis_is_rescaled_alone_and_the_empty_copy_is_named(self) -> None:
        # Two of OGS-00011's Analyses hold no Overflow cell: no window can reach one there.
        self.build(overflow=[c for c in RESCALED_OVERFLOW if c[1] != 0],
                   parent_overflow=[c for c in PARENT_OVERFLOW if c[1] != 0])
        read = self.publish()["correction"]["read_back"]
        self.assertEqual(read["held_none"], ["the Overflow"])
        self.assertNotIn("the Overflow", read["copies"])

    def test_a_top_hit_tier_with_no_row_of_a_rescaled_analysis_is_named_not_required(self) -> None:
        self.build(top_hits=[c for c in RESCALED_TOP_HITS if c[1] != 0],
                   parent_top_hits=[c for c in PARENT_TOP_HITS if c[1] != 0])
        self.assertEqual(self.publish()["correction"]["read_back"]["held_none"], ["the Top-Hit tier"])

    def test_a_subset_answer_is_compared_in_bounded_batches(self) -> None:
        # query-analysis takes no region; its answer is decoded as a stream, both releases in step, a batch at a time.
        from ogstores import correction_review
        seen: list[int] = []
        real = correction_review._columns

        def columns(rows: Any, where: str) -> Any:
            if "Indexed Variant Subset" in where:
                seen.append(len(rows))
            return real(rows, where)

        self.build()
        with mock.patch.object(correction_review, "READ_BACK_BATCH_ROWS", 1), \
                mock.patch.object(correction_review, "_columns", columns):
            self.publish()
        self.assertEqual(seen, [1, 1, 1, 1], "A1's two subset rows, from each release, one row a batch")
        with self.subTest("a subset row that was not rescaled, in its own batch"):
            self.build(subset=PARENT_SUBSET)
            with mock.patch.object(correction_review, "READ_BACK_BATCH_ROWS", 1):
                self.refused("Indexed Variant Subset hm3")

    def test_a_tier_row_must_copy_its_association_in_the_candidate(self) -> None:
        # 0.3126 sits within 2**-10 of its predecessor's 0.125 times 2.5, but not within the engine's 1e-6 of
        # the plane's 0.3125 it copies: the two copies would drift apart.
        drifted = [(0, 0, 4.0, 0.3126, 0.3), (0, 1, -2.0, 0.25, 0.3)]
        self.build()
        # A1's one row in each tier, held to the plane's 0.3125.
        self.assertEqual(self.publish()["correction"]["read_back"]["tier_rows_copying_their_association"], 2)
        self.build(top_hits=drifted)
        self.refused("does not copy its association")
        self.build(top_hits=RESCALED_TOP_HITS, dense_top_hits=drifted)
        self.refused("does not copy its association")

    def test_each_top_hit_tier_is_read_back_for_the_rescaled_analyses(self) -> None:
        # The engine's query-top-hits cannot ask for one Analysis, so each 5e-8 tier is read by its offsets.
        for which, breaks in (("data.zarr/top_hits/p_5e_08", {"top_hits": PARENT_TOP_HITS,
                                                              "dense_top_hits": RESCALED_TOP_HITS}),
                              ("dense/data.zarr/top_hits/p_5e_08", {"dense_top_hits": PARENT_TOP_HITS})):
            with self.subTest(tier=which):
                self.build(**breaks)
                self.refused(f"the read-back of A1 in the Top-Hit tier {which}")

    def test_an_acceptance_must_name_its_read_back_windows_and_its_unsettled_analyses(self) -> None:
        for key in ("read_back", "unsettled"):
            with self.subTest(key=key):
                self.build(drop=(key,))
                self.refused(f"missing keys ['{key}']")
        with self.subTest(empty="read_back"):
            self.build(accept={"read_back": []})
            self.refused("read_back")

    def test_read_back_regions_wider_than_64_bands_of_25_kb_are_refused(self) -> None:
        # Each band is one engine query of each release, about 2 s of start-up on OGS-00011 alone.
        self.build(accept={"read_back": ["1:1-1000000", "2:1-625000"]})
        self.refused("span 65 bands of 25 kb")

    def test_an_unsettled_analysis_must_be_named_in_the_erratum(self) -> None:
        self.build(accept={"unsettled": ["A2"]})
        self.refused("does not name the unsettled A2")
        self.build(accept={"unsettled": ["A2"], "erratum": "A1 is now log odds; A2's scale is unsettled and unchanged."})
        self.assertEqual(self.publish()["correction"]["unsettled"], ["A2"])

    def test_an_observed_only_release_is_refused(self) -> None:
        for which in ("parent_state", "candidate_state"):
            with self.subTest(which=which):
                self.build(**{which: "observed_only"})
                self.refused("not Reference-Completed")

    def test_a_file_the_live_store_gained_after_the_copy_is_refused(self) -> None:
        def add_subset() -> None:
            (self.live / "dense/data.zarr/indexed_subsets/gwas_hits").mkdir(parents=True)
            (self.live / "dense/data.zarr/indexed_subsets/gwas_hits/zarr.json").write_text("{}")

        self.build(after_copy=add_subset)
        self.refused("the candidate lacks 1 file(s) the live Store holds: ['dense/data.zarr/indexed_subsets/gwas_hits/zarr.json']")

    def test_a_file_rescale_effects_never_writes_that_changed_is_refused(self) -> None:
        self.build(after_copy=lambda: (self.staged / "dense/data.zarr/eaf/c/0").write_text("other frequencies"))
        self.refused("files rescale-effects never writes: ['dense/data.zarr/eaf/c/0']")

    def test_a_rescale_acceptance_carrying_a_completions_links_is_refused(self) -> None:
        self.build(accept={"links": []})
        self.refused("unknown keys ['links']")

    # -- seam 3: interruption --

    def test_a_run_killed_before_its_marker_leaves_the_bundle_describing_the_live_store(self) -> None:
        from ogstores import run, staged_publication

        class Killed(BaseException):
            pass

        def kill(name: str) -> None:
            if name == "publication-started":
                raise Killed(name)

        self.build()
        # A kill runs no rollback: whatever was written before the marker stays written.
        with mock.patch.object(run, "fault_boundary", side_effect=kill), \
                mock.patch.object(staged_publication, "_roll_back", return_value=[]), self.assertRaises(Killed):
            self.publish()
        self.assertFalse(self.marker.exists())
        self.assertEqual((self.root / "analyses.tsv").read_bytes(), self.bundle_before,
                         "the bundle still describes the Store that serves")
        self.assertEqual((self.root / "validation.yaml").read_bytes(), self.validation_before)

    def test_a_run_stopped_after_the_swap_ends_with_the_bundle_and_the_store_agreeing(self) -> None:
        from ogstores import release, run

        class Stopped(Exception):
            pass

        def stop(name: str) -> None:
            if name == "store-published":
                raise Stopped(name)

        self.build()
        with mock.patch.object(run, "fault_boundary", side_effect=stop), self.assertRaises(Stopped):
            self.publish()
        invocation = self.serving_invocation()
        release.recover_publication(invocation, STORE_ID, self.artifacts)
        self.assert_published()
        self.assertEqual(self.bundle_rows()["A1"]["stored_effect_scale"], "log_or")
        self.assertEqual(self.bundle_rows()["A2"]["stored_effect_scale"], "sd")

    def crlf(self) -> bytes:
        """Respell the bundle's rows with CRLF, as Python's csv writer writes them by default; bundle-check accepts it."""
        path = self.root / "analyses.tsv"
        data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        path.write_bytes(data)
        materialise_work(self.root, self.artifacts)
        self.bundle_before = data
        self.assertEqual(data.count(b"\r\n"), data.count(b"\n"), "every line ends CRLF")
        return data

    def assert_crlf_rescaled(self, before: bytes) -> None:
        after = (self.root / "analyses.tsv").read_bytes()
        self.assertEqual(after.count(b"\r\n"), after.count(b"\n"), "the rows keep the file's own line endings")
        self.assertEqual(self.bundle_rows()["A1"]["stored_effect_scale"], "log_or")
        a2 = [line for line in before.split(b"\r\n") if line.startswith(b"A2\t")]
        self.assertEqual([line for line in after.split(b"\r\n") if line.startswith(b"A2\t")], a2)
        kept = list((self.live.parent / "replaced").glob("*/bundle/analyses.tsv"))
        self.assertEqual([k.read_bytes() for k in kept], [before], "the archive keeps the original bytes")

    def test_a_crlf_bundle_is_published_with_its_own_line_endings(self) -> None:
        self.build()
        before = self.crlf()
        self.publish()
        self.assert_published()
        self.assert_crlf_rescaled(before)

    def test_a_crlf_bundle_stopped_after_the_swap_is_finished_by_recovery(self) -> None:
        from ogstores import release, run

        class Stopped(Exception):
            pass

        def stop(name: str) -> None:
            if name == "store-published":
                raise Stopped(name)

        self.build()
        before = self.crlf()
        with mock.patch.object(run, "fault_boundary", side_effect=stop), self.assertRaises(Stopped):
            self.publish()
        release.recover_publication(self.serving_invocation(), STORE_ID, self.artifacts)
        self.assert_published()
        self.assert_crlf_rescaled(before)

    def test_a_crlf_bundle_killed_before_its_marker_agrees_with_the_store_after_a_snapshot_restore(self) -> None:
        import json
        from ogstores import paths, release, run, staged_publication

        class Killed(BaseException):
            pass

        def kill(name: str) -> None:
            if name == "publication-started":
                raise Killed(name)

        self.build()
        before = self.crlf()
        with mock.patch.object(run, "fault_boundary", side_effect=kill), \
                mock.patch.object(staged_publication, "_roll_back", return_value=[]), self.assertRaises(Killed):
            self.publish()
        release.resolve_snapshot(self.serving_invocation(), STORE_ID, self.artifacts, "restore")
        self.assertEqual(json.loads((self.live / "manifest.json").read_text())["release_id"], PARENT_ID)
        self.assertEqual((self.root / "analyses.tsv").read_bytes(), before, "the bundle describes the Store that serves")
        for leftover in paths.work_dir(STORE_ID, root=self.artifacts).glob("correction-*"):
            shutil.rmtree(leftover)
        paths.partial_store_path(STORE_ID, root=self.artifacts).rename(self.staged)
        self.publish()
        self.assert_published()
        self.assert_crlf_rescaled(before)

    def test_a_recorded_unrecorded_opt_out_of_per_variant_n_is_carried_through(self) -> None:
        import csv
        text = (self.root / "analyses.tsv").read_text(encoding="utf-8")
        rows = list(csv.DictReader(io.StringIO(text), delimiter="\t"))
        for r in rows:
            if r["analysis_id"] == "A2":
                r[REASON_COLUMN] = "n column is a placeholder"
        (self.root / "analyses.tsv").write_text(store_table(rows, SCALE_BUNDLE_COLUMNS), encoding="utf-8")
        materialise_work(self.root, self.artifacts)
        exception = {"analysis_id": "A2", "sample_size": "1000", "reason": "n column is a placeholder"}
        record = yaml.safe_load((self.root / "validation.yaml").read_text(encoding="utf-8"))
        (self.root / "validation.yaml").write_text(yaml.safe_dump(
            {**record, "correction": {"producer": "correction", "unrecorded_exclusions": [exception]}}))
        self.build()
        published = self.publish()["correction"]
        self.assertEqual(published["unrecorded_exclusions"], [exception])
        self.assertTrue(any("A2" in d for d in published["deviations"]), published["deviations"])

    def test_an_opt_out_the_previous_record_never_accepted_is_refused(self) -> None:
        import csv
        text = (self.root / "analyses.tsv").read_text(encoding="utf-8")
        rows = list(csv.DictReader(io.StringIO(text), delimiter="\t"))
        for r in rows:
            if r["analysis_id"] == "A2":
                r[REASON_COLUMN] = "n column is a placeholder"
        (self.root / "analyses.tsv").write_text(store_table(rows, SCALE_BUNDLE_COLUMNS), encoding="utf-8")
        materialise_work(self.root, self.artifacts)
        self.build()
        self.refused("A2's opt-out of per-variant N")

    def test_the_increment_history_is_carried_and_the_rescale_is_the_latest_publisher(self) -> None:
        import json
        entry = {"increment": 1, "release_id": "OGS-00091-i1", "manifest_sha256": "a" * 64,
                 "exclusions_sha256": "b" * 64, "erratum": {"text": "X2 was removed"}}
        record = yaml.safe_load((self.root / "validation.yaml").read_text(encoding="utf-8"))
        (self.root / "validation.yaml").write_text(yaml.safe_dump({**record, "increments": [entry]}))
        self.build()
        published = self.publish()
        register = json.loads((self.records / "completion-register.json").read_text())
        self.assertEqual(published["increments"], [entry])
        self.assertEqual(register["increments"], [entry])
        self.assertEqual(published["correction"]["after_increments"], 1)
        self.assertEqual(amendment.membership_changes(self.load(), self.artifacts), [])

    def test_a_forced_rebuild_of_a_rescaled_release_is_refused_by_name_until_its_rows_apply_it(self) -> None:
        self.build()
        amendment.refuse_changed_bundles([STORE_ID], registry_root=self.registry, artifact_root=self.artifacts,
                                         forced=[STORE_ID])
        self.publish()
        # undo_sd is in the rows alone: log odds with no SD, as the correction left them.
        amendment.refuse_changed_bundles([STORE_ID], registry_root=self.registry, artifact_root=self.artifacts,
                                         forced=[STORE_ID])
        text = (self.root / "analyses.tsv").read_text(encoding="utf-8")
        reader = csv.DictReader(io.StringIO(text), delimiter="\t")
        before = {k: v for k, v in A1_BEFORE.items() if k != "original_sd_dispersion"}
        rows = [{**r, **before} if r["analysis_id"] == "A1" else r for r in reader]
        (self.root / "analyses.tsv").write_text(store_table(rows, tuple(reader.fieldnames or ())), encoding="utf-8")
        with self.assertRaises(amendment.AmendmentError) as caught:
            amendment.refuse_changed_bundles([STORE_ID], registry_root=self.registry, artifact_root=self.artifacts,
                                             forced=[STORE_ID])
        self.assertIn(RESCALED_ID, str(caught.exception))
        self.assertIn("corrections/effect-scale-20261227.tsv", str(caught.exception))
        self.assertIn("original_sd='2.5' (corrected: '')", str(caught.exception))

    def serving_invocation(self) -> Any:
        from ogstores import paths, release
        serving = self.scratch / "serving"
        (serving / "stores" / STORE_ID).mkdir(parents=True, exist_ok=True)
        (serving / "artifacts" / STORE_ID).mkdir(parents=True, exist_ok=True)
        (serving / "stores" / STORE_ID / "validation.yaml").write_text(self.validation_before.decode())
        environment = mock.patch.dict(os.environ, {paths.SERVING_ARTIFACT_ROOT_ENV: str(serving / "artifacts"),
                                                   paths.SERVING_REGISTRY_ROOT_ENV: str(serving / "stores")})
        environment.start()
        self.addCleanup(environment.stop)
        return release.Invocation(stage=True, config={"registry_root": str(self.registry),
                                                      "artifact_root": str(self.artifacts)})

    def test_a_run_stopped_before_its_marker_rolls_back_with_nothing_published(self) -> None:
        from ogstores import publish_correction, staged_publication
        self.build()
        with mock.patch.object(publish_correction, "_stage_work", side_effect=KeyboardInterrupt), \
                self.assertRaises(staged_publication.Interrupted) as caught:
            self.publish()
        self.assertEqual(caught.exception.state, staged_publication.ROLLED_BACK)
        self.assert_nothing_published()

    def test_a_run_stopped_after_its_marker_is_finished_by_the_operators_recovery(self) -> None:
        from ogstores import release, run

        class Stopped(Exception):
            pass

        def stop(name: str) -> None:
            if name == "marker-written":
                raise Stopped(name)

        self.build()
        with mock.patch.object(run, "fault_boundary", side_effect=stop), self.assertRaises(Stopped):
            self.publish()
        self.assertTrue(self.marker.is_file())
        self.assertEqual((self.root / "analyses.tsv").read_bytes(), self.bundle_before,
                         "the bundle rows wait in the marker's staged work until the Store is swapped")
        serving = self.scratch / "serving"
        (serving / "stores" / STORE_ID).mkdir(parents=True)
        (serving / "artifacts" / STORE_ID).mkdir(parents=True)
        (serving / "stores" / STORE_ID / "validation.yaml").write_text(self.validation_before.decode())
        invocation = release.Invocation(stage=True, config={"registry_root": str(self.registry),
                                                            "artifact_root": str(self.artifacts)})
        from ogstores import paths
        environment = mock.patch.dict(os.environ, {paths.SERVING_ARTIFACT_ROOT_ENV: str(serving / "artifacts"),
                                                   paths.SERVING_REGISTRY_ROOT_ENV: str(serving / "stores")})
        environment.start()
        self.addCleanup(environment.stop)
        self.assertEqual(release.recover_publication(invocation, STORE_ID, self.artifacts),
                         f"release: completed the interrupted publication of {STORE_ID}")
        self.assertEqual(self.assert_published()["correction"]["outcome"], "effect_scale_corrected")
        self.assertEqual(self.bundle_rows()["A1"]["stored_effect_scale"], "log_or")

    def load(self) -> bundle.Bundle:
        return bundle.load(STORE_ID, registry_root=self.registry)


class TestARebuildOfGCST90029005(unittest.TestCase):
    """A forced rebuild of a rescaled release waits until its bundle applies the correction (ADR 0046 §9-10).

    GCST90029005 is BOLT-LMM on a 0/1 trait with 92,068 cases of 247,331: `rescale-effects` multiplied its
    effects by 1/(k(1-k)) = 4.279 to make log odds. Its file holds the 0/1 effects, so a rebuild from it under
    the corrected labels would store SEs 4.279 times too small; only its linear_0_1 copy holds log odds.
    """

    ID = "GCST90029005"
    ORIGINAL = "d690245f33159c59f10d5a27a1ae548264e063cd4b26f661ecad71af4b33d300"
    REPAIRED = "5" * 64
    TO = {"stored_effect_scale": "log_or", "original_effect_scale": "log_or", "original_sd": "",
          "original_sd_method": "binary_trait", "original_sd_dispersion": "", "sample_size_kind": "case_control",
          "n_cases": "92068", "n_controls": "155263"}

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.registry = Path(temporary.name) / "stores"
        self.registry.mkdir()
        k = 92068 / (92068 + 155263)
        self.factor = 1 / (k * (1 - k))
        self.assertAlmostEqual(self.factor, 4.279, places=3)
        corrected = {**row(self.ID), **{c: v for c, v in self.TO.items() if c != "original_sd_dispersion"},
                     "sample_size": "247331", "checksum": self.ORIGINAL, REASON_COLUMN: ""}
        self.root = write_hybrid_bundle(self.registry, rows=[corrected, {**row("A2"), "original_sd": "",
                                        "n_cases": "", "n_controls": "", REASON_COLUMN: ""}],
                                        columns=SCALE_BUNDLE_COLUMNS)
        record = yaml.safe_load((self.root / "validation.yaml").read_text(encoding="utf-8"))
        record[correction_review.EFFECT_SCALE_HISTORY] = [{
            "release_id": RESCALED_ID, "table": {"path": "corrections/effect-scale-20261227.tsv", "sha256": "c" * 64},
            "rescaled": [{"analysis_id": self.ID, "basis": "linear_0_1", "factor": self.factor,
                          "from": {"stored_effect_scale": "sd", "original_sd": "0.483403"}, "to": dict(self.TO)}]}]
        (self.root / "validation.yaml").write_text(yaml.safe_dump(record), encoding="utf-8")

    def refusal(self) -> str | None:
        try:
            amendment.refuse_changed_bundles([STORE_ID], registry_root=self.registry,
                                             artifact_root=self.registry.parent / "artifacts", forced=[STORE_ID])
        except amendment.AmendmentError as exc:
            return str(exc)
        return None

    def set_checksum(self, checksum: str) -> None:
        text = (self.root / "analyses.tsv").read_text(encoding="utf-8")
        reader = csv.DictReader(io.StringIO(text), delimiter="\t")
        rows = [{**r, "checksum": checksum} if r["analysis_id"] == self.ID else r for r in reader]
        (self.root / "analyses.tsv").write_text(store_table(rows, tuple(reader.fieldnames or ())), encoding="utf-8")

    def record_repair(self, repair: str, sha256: str, case_fraction: float | None = 92068 / 247331) -> None:
        parameters = json.dumps({"case_fraction": case_fraction}) if case_fraction is not None else ""
        (self.root / "sidecars").mkdir(exist_ok=True)
        (self.root / amendment.SOURCE_REPAIRS_SIDECAR).write_text(
            "analysis_id\trepair\tfault\toriginal_sha256\tsha256\tparameters\n"
            f"{self.ID}\t{repair}\teffect_on_0_1_scale\t{self.ORIGINAL}\t{sha256}\t{parameters}\n", encoding="utf-8")

    def test_from_its_original_file_the_rebuild_is_refused_with_its_factor(self) -> None:
        found = self.refusal()
        self.assertIsNotNone(found)
        self.assertIn(f"{self.ID} was rescaled by linear_0_1 (x4.279)", found)
        self.assertIn("names no linear_0_1 copy", found)

    def test_a_repair_record_for_other_bytes_does_not_lift_it(self) -> None:
        self.record_repair("linear_0_1", self.REPAIRED)
        self.assertIn(f"not the linear_0_1 copy '{self.REPAIRED}'", self.refusal() or "")
        self.set_checksum(self.REPAIRED)
        self.record_repair("se_from_p", self.REPAIRED)
        self.assertIn("names no linear_0_1 copy", self.refusal() or "")

    def test_from_its_linear_0_1_copy_under_the_corrected_columns_it_is_let_through(self) -> None:
        self.set_checksum(self.REPAIRED)
        self.record_repair("linear_0_1", self.REPAIRED)
        self.assertIsNone(self.refusal())

    def test_a_copy_made_with_other_counts_than_its_row_does_not_lift_it(self) -> None:
        """GCST90029031's first copy took k = 0.414 where the approved counts give 0.121, so its effects
        would be 56% too small under them; the gate compares the copy's k with the row's counts (#643)."""
        self.set_checksum(self.REPAIRED)
        self.record_repair("linear_0_1", self.REPAIRED, case_fraction=0.413837911)
        self.assertIn("case_fraction 0.413838, not 0.372246", self.refusal() or "")
        self.record_repair("linear_0_1", self.REPAIRED, case_fraction=None)
        self.assertIn("records no parameters", self.refusal() or "")

    def test_a_label_a_correction_set_is_not_lost_by_a_rebuild(self) -> None:
        self.set_checksum(self.REPAIRED)
        self.record_repair("linear_0_1", self.REPAIRED)
        path = self.root / "validation.yaml"
        record = yaml.safe_load(path.read_text(encoding="utf-8"))
        to = record[correction_review.EFFECT_SCALE_HISTORY][0]["rescaled"][0]["to"]
        for labels, refusal in ((NO_LABELS, None), (BY_SMOKING, "row has no effect_exposure (corrected: 'current smoking')")):
            with self.subTest(labels=labels):
                to.update(labels)
                path.write_text(yaml.safe_dump(record), encoding="utf-8")
                found = self.refusal()
                self.assertIsNone(found) if refusal is None else self.assertIn(refusal, found or "")

    def test_an_analysis_the_bundle_no_longer_builds_needs_nothing(self) -> None:
        text = (self.root / "analyses.tsv").read_text(encoding="utf-8")
        reader = csv.DictReader(io.StringIO(text), delimiter="\t")
        rows = [{**r, "exclude_from_build": "true", "inclusion_reason": "excluded: remove: owner"}
                if r["analysis_id"] == self.ID else r for r in reader]
        (self.root / "analyses.tsv").write_text(store_table(rows, tuple(reader.fieldnames or ())), encoding="utf-8")
        self.assertIsNone(self.refusal())


class TestTheTopHitTierRead(unittest.TestCase):
    """A Top-Hit tier is read once per shard it touches, whatever the number of rescaled Analyses in it."""

    def test_each_shard_of_each_array_is_read_once(self) -> None:
        import numpy as np
        import zarr
        from ogstores import correction_review
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as scratch:
            group = zarr.open_group(scratch, mode="w")
            # Three Analyses' hits over six rows, in shards of four: rows 0-3 and 4-5.
            columns = {"analysis_offsets": np.array([0, 1, 3, 6], dtype="uint64"),
                       "variant_index": np.arange(6, dtype="uint32"), "z": np.arange(6, dtype="float32") + 5,
                       "se": np.arange(6, dtype="float32") / 8 + 0.125, "eaf": np.full(6, 0.25, dtype="float32")}
            for name, data in columns.items():
                if name == "analysis_offsets":
                    group.create_array(name, data=data, chunks=(4,))
                else:
                    group.create_array(name, data=data, chunks=(2,), shards=(4,))
            reads: list[str] = []
            real = zarr.Array.__getitem__

            def counted(array: Any, selection: Any) -> Any:
                reads.append(array.basename)
                return real(array, selection)

            with mock.patch.object(zarr.Array, "__getitem__", counted):
                got = correction_review._tier_columns(Path(scratch), [0, 1, 2], "the fixture tier")
        self.assertEqual(got["variant_index"].tolist(), [0, 1, 2, 3, 4, 5])
        self.assertEqual(got["analysis_index"].tolist(), [0, 1, 1, 2, 2, 2])
        self.assertEqual(got["se"].tolist(), [0.125, 0.25, 0.375, 0.5, 0.625, 0.75])
        self.assertEqual({name: reads.count(name) for name in set(reads)},
                         {"analysis_offsets": 1, "variant_index": 2, "z": 2, "se": 2, "eaf": 2})


class TestARescaleOfAnIncrementsAnalysis(unittest.TestCase):
    """An Analysis a published Increment admitted keeps its declared row there; an accepted effect-scale correction
    may change that row's scale columns in the bundle, and nothing else (ADR 0046 §10)."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.registry = Path(temporary.name) / "stores"
        self.registry.mkdir()
        self.artifacts = artifacts = Path(temporary.name) / "artifacts"
        self.blank = blank = {"original_sd": "", "n_cases": "", "n_controls": "", REASON_COLUMN: ""}
        self.root = write_hybrid_bundle(self.registry, rows=[{**row(a), **blank} for a in ("A1", "A2")],
                                        columns=SCALE_BUNDLE_COLUMNS)
        directory = write_increment(self.root, rows=[{**row("N1"), **blank}], columns=SCALE_BUNDLE_COLUMNS)
        accept(directory)
        publish_increment(self.root, 1, artifacts)

    def errors(self) -> list[str]:
        return list(bundle.check(bundle.load(STORE_ID, registry_root=self.registry), registry_root=self.registry))

    def edit_n1(self, **cells: str) -> None:
        self.edit("N1", **cells)

    def edit(self, analysis_id: str, **cells: str) -> None:
        import csv
        text = (self.root / "analyses.tsv").read_text(encoding="utf-8")
        reader = csv.DictReader(io.StringIO(text), delimiter="\t")
        rows = [{**r, **cells} if r["analysis_id"] == analysis_id else r for r in reader]
        (self.root / "analyses.tsv").write_text(store_table(rows, tuple(reader.fieldnames or ())), encoding="utf-8")

    def record_rescale(self, to: dict[str, str], analysis_id: str = "N1", *, after: str = "release-1",
                       release_id: str = RESCALED_ID) -> None:
        """What publish-correction records: the release it rescaled (`after`) and the one it published."""
        record = yaml.safe_load((self.root / "validation.yaml").read_text(encoding="utf-8")) or {}
        record.setdefault("effect_scale_corrections", []).append({
            "release_id": release_id, "replaced_release_id": after,
            "table": {"path": "corrections/effect-scale-20261227.tsv", "sha256": "c" * 64},
            "rescaled": [{"analysis_id": analysis_id, "basis": "undo_sd", "factor": 2.5, "from": {}, "to": to}]})
        (self.root / "validation.yaml").write_text(yaml.safe_dump(record), encoding="utf-8")

    def rescale(self, analysis_id: str, *, after: str, release_id: str = RESCALED_ID, **counts: str) -> None:
        """An accepted effect-scale correction of `analysis_id` to log odds, published on release `after`."""
        corrected = {"stored_effect_scale": "log_or", "original_effect_scale": "log_or",
                     "original_sd_method": "binary_trait", "sample_size_kind": "case_control", "n_cases": "300",
                     "n_controls": "700", **counts}
        self.edit(analysis_id, **corrected)
        self.record_rescale({**corrected, "original_sd": "", "original_sd_dispersion": ""}, analysis_id,
                            after=after, release_id=release_id)

    def replace(self, number: int, analysis_id: str, **counts: str) -> None:
        """Increment `number` replaces `analysis_id` from a repaired source with corrected case counts, and publishes."""
        from test_increments import ERRATUM, FAULT, read_rows, repaired
        held = next(r for r in read_rows(self.root / "analyses.tsv") if r["analysis_id"] == analysis_id)
        new = {**held, **{k: v for k, v in repaired(analysis_id).items() if k in ("source_file", "checksum")}, **counts}
        directory = write_increment(self.root, number, rows=[new], columns=SCALE_BUNDLE_COLUMNS, erratum=ERRATUM,
                                    replacements=[{**FAULT, "repaired": ["checksum", *counts],
                                                   "analysis_ids": [analysis_id]}])
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        write_texts(directory, increment.superseded(loaded, increment.get(loaded, number)))
        accept(directory)
        self.assertEqual(self.errors(), [])
        publish_increment(self.root, number, self.artifacts)

    def test_a_correction_published_before_a_replacement_is_not_applied_over_it(self) -> None:
        """OGS-00011's planned order: rescale, then a splice that replaces the rescaled Analysis."""
        self.rescale("N1", after="release-1")
        self.assertEqual(self.errors(), [])
        self.replace(2, "N1", n_cases="350", n_controls="650")
        self.assertEqual(self.errors(), [])

    def test_a_correction_a_replacement_and_a_correction_each_apply_in_their_order(self) -> None:
        self.rescale("N1", after="release-1", release_id="rescaled-1")
        self.replace(2, "N1", n_cases="350", n_controls="650")
        self.rescale("N1", after="release-2", release_id="rescaled-2", n_cases="360", n_controls="640")
        self.assertEqual(self.errors(), [])
        self.edit("N1", n_cases="350", n_controls="650")
        self.assertTrue(any("'N1' is not folded" in e for e in self.errors()),
                        "the later correction's counts are the bundle's")

    def test_a_correction_before_the_first_increment_is_placed_by_the_release_it_published(self) -> None:
        """It rescaled the release Phase A built, which no increment names; increment 1 was spliced onto its own."""
        self.rescale("A1", after="the-release-phase-a-built", release_id="release-0")
        self.assertEqual(self.errors(), [])
        self.replace(2, "A1", n_cases="320", n_controls="680")
        self.assertEqual(self.errors(), [])

    def forced(self) -> None:
        amendment.refuse_changed_bundles([STORE_ID], artifact_root=self.artifacts, registry_root=self.registry,
                                         forced={STORE_ID})

    def test_a_forced_rebuild_holds_a_row_to_the_corrections_published_before_it_only(self) -> None:
        """The guard places corrections in publication order, as the fold does (#643 final review).

        A1 was rescaled to 300/700, then replaced by an increment with 320/680: the replacement's row
        is what a rebuild builds, and the rescale never touched it.
        """
        self.rescale("A1", after="the-release-phase-a-built", release_id="release-0")
        self.replace(2, "A1", n_cases="320", n_controls="680")
        self.assertEqual(self.errors(), [])
        self.forced()
        # A later correction of the replacement governs it again.
        self.rescale("A1", after="release-2", release_id="rescaled-2", n_cases="330", n_controls="670")
        self.assertEqual(self.errors(), [])
        self.forced()
        self.edit("A1", n_cases="320", n_controls="680")
        with self.assertRaises(amendment.AmendmentError) as caught:
            self.forced()
        self.assertIn("rescaled-2", str(caught.exception))
        self.assertNotIn("release-0 rescaled", str(caught.exception))

    def test_a_correction_placed_on_no_release_of_the_bundle_is_refused(self) -> None:
        self.rescale("N1", after="a-release-no-increment-or-correction-made")
        self.assertTrue(any("rescaled release 'a-release-no-increment-or-correction-made'" in e
                            for e in self.errors()), self.errors())

    def test_a_rescaled_retry_of_a_withdrawn_add_frees_the_withdrawn_increment(self) -> None:
        from test_increments import write_mixed_increment
        shutil.rmtree(self.root)
        self.root = write_hybrid_bundle(self.registry, columns=SCALE_BUNDLE_COLUMNS, rows=[
            {**row(a), **self.blank} for a in ("A1", "A2", "A3")] + [
            {**row("X1", excluded="no_build_eligible_rows"), **self.blank}])
        first = write_mixed_increment(self.root, number=1, columns=SCALE_BUNDLE_COLUMNS)
        accept(first)
        edit_increment(first, status="withdrawn")
        accept(write_mixed_increment(self.root, number=2, columns=SCALE_BUNDLE_COLUMNS))
        publish_increment(self.root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])
        self.rescale("N1", after="release-2")
        self.assertEqual(self.errors(), [])

    def test_the_fixture_publishes_n1_through_an_increment(self) -> None:
        self.assertEqual(self.errors(), [])

    def test_its_scale_columns_follow_the_accepted_correction(self) -> None:
        corrected = {"stored_effect_scale": "log_or", "original_effect_scale": "log_or",
                     "original_sd_method": "binary_trait", "sample_size_kind": "case_control", "n_cases": "300",
                     "n_controls": "700"}
        self.edit_n1(**corrected)
        self.assertTrue(any("'N1' is not folded" in e for e in self.errors()), "no correction is recorded yet")
        self.record_rescale({**corrected, "original_sd": "", "original_sd_dispersion": ""})
        self.assertEqual(self.errors(), [])

    def test_an_analysis_replaced_then_rescaled_still_checks_and_a_later_increment_plans_on_it(self) -> None:
        """A published Increment replaces A1 from a repaired source; a correction then rescales it (#643)."""
        from ogstores.increment_plan import plan_increment
        from test_increments import ERRATUM, FAULT, repaired

        replacement = write_increment(self.root, 2, rows=[{**repaired("A1"), **self.blank}],
                                      columns=SCALE_BUNDLE_COLUMNS, erratum=ERRATUM,
                                      replacements=[{**FAULT, "analysis_ids": ["A1"]}])
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        write_texts(replacement, increment.superseded(loaded, increment.get(loaded, 2)))
        accept(replacement)
        self.assertEqual(self.errors(), [])
        publish_increment(self.root, 2, self.artifacts)
        self.assertEqual(self.errors(), [])
        corrected = {"stored_effect_scale": "log_or", "original_effect_scale": "log_or",
                     "original_sd_method": "binary_trait", "sample_size_kind": "case_control", "n_cases": "300",
                     "n_controls": "700"}
        self.edit("A1", **corrected)
        self.assertTrue(any("'A1' is not folded" in e for e in self.errors()), "no correction is recorded yet")
        self.record_rescale({**corrected, "original_sd": "", "original_sd_dispersion": ""}, analysis_id="A1",
                            after="release-2")
        self.assertEqual(self.errors(), [])
        # What the correction's publication does: write the rescaled bundle's work files and record them,
        # the publisher after both Increments.
        from ogstores import paths, plan, resources, run
        materialise_work(self.root, self.artifacts)
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        completion = next(step for step in plan.plan(loaded, self.artifacts) if step.name == "complete")
        record = paths.record_path(STORE_ID, "complete", self.artifacts)
        run.write_record_atomically({"planned_argv": completion.argv}, record)
        register_path = paths.record_path(STORE_ID, "completion-register", self.artifacts)
        register = run.read_record(register_path)
        run.write_record_atomically({**register, "success": True, "inputs": [str(record)], "correction": {
            "producer": amendment.CORRECTION_STEP, "after_increments": 2,
            "manifest_sha256": resources.sha256_file(paths.build_manifest_path(STORE_ID, root=self.artifacts)),
            "exclusions_sha256": resources.sha256_file(
                paths.build_manifest_sidecar_path(STORE_ID, root=self.artifacts)),
        }}, register_path)
        accept(write_increment(self.root, 3, rows=[{**row("N2"), **self.blank}], columns=SCALE_BUNDLE_COLUMNS))
        self.assertEqual(self.errors(), [])
        build = yaml.safe_load((self.root / "build.yaml").read_text(encoding="utf-8"))
        build["build"]["options"]["variant-reference"] = str(self.artifacts / "variants.tsv")
        (self.root / "build.yaml").write_text(yaml.safe_dump(build), encoding="utf-8")
        loaded = bundle.load(STORE_ID, registry_root=self.registry)
        planned = plan_increment(loaded, 3, self.artifacts, source_format="0.3.0")
        splice = planned.steps[-1].argv
        self.assertEqual(splice[1], "splice-release")
        self.assertNotIn("A1", splice)
        self.assertEqual([r["analysis_id"] for r in csv.DictReader(
            io.StringIO(Path(planned.source_manifest).read_text(encoding="utf-8")), delimiter="\t")], ["N2"])

    def test_any_other_column_still_holds_to_the_increments_row(self) -> None:
        corrected = {"stored_effect_scale": "log_or", "original_effect_scale": "log_or",
                     "original_sd_method": "binary_trait", "sample_size_kind": "case_control", "n_cases": "300",
                     "n_controls": "700"}
        self.edit_n1(**corrected, sample_size="2000")
        self.record_rescale(corrected)
        self.assertTrue(any("'N1' is not folded" in e for e in self.errors()))


class TestDocumentedCorrectionCommands(unittest.TestCase):
    """Every `rescale-effects` and `publish-correction` command the workflow spec shows parses as written.

    The spec once passed the table as `--table`, which the pinned engine refuses before staging
    anything (#643 final review): the table is `rescale-effects`' second positional argument.
    """

    SPEC = Path(candidate_workflow.REPO_ROOT) / "docs" / "spec" / "store-release-workflow.md"

    def commands(self, program: str) -> list[list[str]]:
        """Each shown command for `program`: inline code and code blocks, continuations joined."""
        import shlex
        text = self.SPEC.read_text(encoding="utf-8").replace("\\\n", " ")
        found = []
        for snippet in re.findall(r"`([^`\n]+)`", text) + re.findall(r"```[a-z]*\n(.*?)```", text, re.S):
            for line in snippet.splitlines():
                if program in line and line.strip().startswith(("opengwasdb ", "pixi run ")):
                    tokens = shlex.split(line.replace("<", "").replace(">", ""))
                    if program in tokens and tokens[tokens.index(program) + 1:]:
                        found.append(tokens[tokens.index(program) + 1:])
        return found

    def test_each_rescale_effects_command_parses_under_the_pinned_engine(self) -> None:
        shown = self.commands("rescale-effects")
        self.assertTrue(shown, "the spec shows no rescale-effects command")
        executable = shutil.which("opengwasdb")
        if executable is None:
            self.skipTest("no opengwasdb on PATH")
        for arguments in shown:
            with self.subTest(command=" ".join(arguments)):
                # The engine parses every argument before its eager --help answers, so an unknown
                # option still fails here, and nothing is read or written.
                run = subprocess.run([executable, "rescale-effects", *arguments, "--help"],
                                     capture_output=True, text=True, timeout=120)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_each_publish_correction_command_parses(self) -> None:
        from ogstores import publish_correction
        shown = self.commands("publish-correction")
        self.assertGreaterEqual(len(shown), 2, "the spec shows both publish-correction commands")
        for arguments in shown:
            with self.subTest(command=" ".join(arguments)):
                with contextlib.redirect_stderr(io.StringIO()):
                    parsed = publish_correction.parse_args(arguments)
                self.assertEqual(parsed.store_id, "OGS-00011")


if __name__ == "__main__":
    unittest.main()
