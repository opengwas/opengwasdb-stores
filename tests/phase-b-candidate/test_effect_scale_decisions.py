#!/usr/bin/env python3
"""Manifest Generation applies the reviewed effect-scale table, the hits decisions and the
LD panel's frequencies (ADR 0046 §8 and §9; opengwasdb ADR 0123 and 0124; #643).

- ``release_policy.effect_scale_decisions`` builds a listed Analysis on its decided scale,
  through the method tier that stores it, with the decided counts, and only from a source
  whose Acquisition Manifest row carries the decided repair. A rebuild from source then
  gives what ``opengwasdb rescale-effects`` gave the published Store.
- ``release_policy.hits_decisions`` admits an Analysis whose Resolution Record says
  ``hits_disagree``; without a row it is held, with its counts.
- A file the LD panel's frequencies were filled into (#640) is resolved as the panel's:
  ``eaf_source``, the publication's ancestry, ``estimated_from_reference_maf`` and a 1%
  floor; it is never emitted as the study's.

Run from the repository root through the runner:
    pixi run test --suite phase-b-candidate
"""

from __future__ import annotations

import csv
import hashlib
import io
import importlib.metadata
import json
import shutil
import tempfile
import unittest
from dataclasses import fields
from pathlib import Path

import yaml

from manifest_generation import effect_scale_screen
from manifest_generation.candidate_workflow import (
    PANEL_RESOLVER_COLUMNS,
    RESOLVER_MANIFEST_COLUMNS,
    CandidateError,
    derive_resolver_manifest,
    load_candidate_configuration,
    read_analysis_metadata,
    render_resolver_manifest,
)
from manifest_generation.freeze import freeze as freeze_connectors
from manifest_generation.freeze import write_frozen_inventory
from manifest_generation.p_value_tests import (
    DIRECTION_CHECK_COLUMNS,
    EFFECT_SCALE_DECISION_COLUMNS,
    EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS,
    read_effect_scale_decisions,
    read_reviewed_exclusions,
)
from manifest_generation.selection import parse_selection
from manifest_generation.source_inventory import read_inventory
from manifest_generation.source_repair import REPAIRS, REVERSALS
from ogstores import amendment, bundle
from manifest_generation.providers.gwas_catalog import derive_effect_scale_decisions

#: The engine the stand-in resolver reports, as every fresh record does.
TOOL_VERSION = importlib.metadata.version("opengwasdb")

from test_phase_b_candidate import (  # sibling suite's fixture helpers
    FROZEN_AT,
    OUTCOMES,
    REPO_ROOT,
    SELECTION,
    SNAPSHOT_ID,
    STORE_ID,
    FixtureBuilder,
    _read_tsv,
    _run_cli,
)

DECISIONS_HEADER = "\t".join(EFFECT_SCALE_DECISION_COLUMNS) + "\n"
#: With the optional columns: a source already per SD of the trait, and the implied SD accepted (#647).
DECLARED_HEADER = "\t".join((*EFFECT_SCALE_DECISION_COLUMNS, *EFFECT_SCALE_DECISION_OPTIONAL_COLUMNS)) + "\n"
EXCLUSIONS_HEADER = "analysis_id\tsource\treason\n"
DIRECTIONS_HEADER = "\t".join(DIRECTION_CHECK_COLUMNS) + "\n"
#: The scale columns ``rescale-effects`` sets (opengwasdb ``effect_rescale.SCALE_COLUMNS``) that
#: a bundle carries: a rebuild under a decision must emit what the correction wrote.
SCALE_COLUMNS = ("stored_effect_scale", "original_effect_scale", "original_sd", "original_sd_method",
                 "sample_size_kind", "n_cases", "n_controls")
PANEL_ID = "OGL-00007"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class DecisionFixture:
    """The candidate fixture, with repaired files in its Acquisition Manifest, panel records
    beside chosen files, and reviewed tables in its release config."""

    def __init__(self, root: Path, *, repairs: dict[str, str] | None = None,
                 panel: tuple[str, ...] = (), no_ancestry: tuple[str, ...] = (),
                 fill_gaps: tuple[str, ...] = (), parameters: dict[str, dict] | None = None,
                 panel_original: tuple[str, ...] = (),
                 outcomes: dict[str, dict] | None = None) -> None:
        self.fixture = FixtureBuilder(root).build(freeze=False)
        acq = self.fixture.acquisition_manifest_path
        with acq.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            columns, rows = list(reader.fieldnames or ()), list(reader)
        if repairs:
            columns += ["original_location", "original_sha256", "reformat_tool", "fault", "repair"]
            if parameters:
                columns.append("repair_parameters")
            for row in rows:
                repair = repairs.get(row["source_analysis_id"])
                if repair:
                    # The original a repair-source copy was made from, kept beside the source (ADR 0046 §9).
                    original = Path(row["location"]).parent / "original" / Path(row["location"]).name
                    original.parent.mkdir(exist_ok=True)
                    original.write_bytes(b"the original of " + Path(row["location"]).read_bytes())
                    row.update(original_location=str(original), original_sha256=_sha256(original),
                               reformat_tool="manifest_generation.source_repair 4",
                               fault=REPAIRS[repair], repair=repair)
                    if (parameters or {}).get(row["source_analysis_id"]) is not None:
                        row["repair_parameters"] = json.dumps(
                            parameters[row["source_analysis_id"]], sort_keys=True, separators=(",", ":"))
        with acq.open("w", newline="", encoding="utf-8") as handle:
            # As the connector writes it: a JSON cell is never quoted.
            writer = csv.DictWriter(handle, columns, delimiter="\t", lineterminator="\n",
                                    quoting=csv.QUOTE_NONE, quotechar=None)
            writer.writeheader()
            writer.writerows({c: row.get(c) or "" for c in columns} for row in rows)
        for row in rows:
            if row["source_analysis_id"] in panel:
                data = Path(row["location"])
                record = {"analysis_id": row["source_analysis_id"], "frequency_source": PANEL_ID,
                          "panel_id": PANEL_ID, "output_file": str(data), "output_sha256": _sha256(data),
                          # `panel-frequency --fill-gaps` (#649): the file's own frequencies kept, marked
                          # `reported`; the panel's on the rows without one, under the same record fields.
                          "fill_gaps": row["source_analysis_id"] in fill_gaps}
                data.with_name(data.name.removesuffix(".h.tsv.gz") + ".frequency.json").write_text(
                    json.dumps(record), encoding="utf-8")
        for row in rows:
            if row["source_analysis_id"] in panel_original:
                # `panel-frequency` filled the original; repair-source then copied the filled file, so
                # the record sits beside the original, naming its bytes, not beside the copy.
                original = Path(row["original_location"])
                record = {"analysis_id": row["source_analysis_id"], "frequency_source": PANEL_ID,
                          "panel_id": PANEL_ID, "output_file": str(original),
                          "output_sha256": row["original_sha256"],
                          "fill_gaps": row["source_analysis_id"] in fill_gaps}
                original.with_name(original.name.removesuffix(".h.tsv.gz") + ".frequency.json").write_text(
                    json.dumps(record), encoding="utf-8")
        if no_ancestry:
            table = self.fixture.source_metadata_table_path
            with table.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle, delimiter="\t")
                header, metadata = list(reader.fieldnames or ()), list(reader)
            for row in metadata:
                if row["source_analysis_id"] in no_ancestry:
                    row["source_superpopulation"] = ""
            with table.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, header, delimiter="\t", lineterminator="\n")
                writer.writeheader()
                writer.writerows(metadata)
        frozen = freeze_connectors(
            snapshot_id=SNAPSHOT_ID, source_collection_id="gwas-catalog-ssf",
            metadata_table=self.fixture.source_metadata_table_path, acquisition_manifest=acq,
            selection=parse_selection(SELECTION), frozen_at=FROZEN_AT,
        )
        write_frozen_inventory(frozen, self.fixture.inventory_path, self.fixture.provenance_path)
        if outcomes:
            self.fixture.outcomes_path.write_text(json.dumps({**OUTCOMES, **outcomes}), encoding="utf-8")

    def policy(self, key: str, header: str, rows: str) -> Path:
        path = self.fixture.root / f"{key}.tsv"
        path.write_text(header + rows, encoding="utf-8")
        document = yaml.safe_load(self.fixture.config_path.read_text())
        document["release_policy"][key] = str(path)
        self.fixture.config_path.write_text(yaml.safe_dump(document))
        return path

    def decide(self, rows: str) -> Path:
        return self.policy("effect_scale_decisions", DECISIONS_HEADER, rows)

    def sha256_of(self, analysis_id: str) -> str:
        """The checksum of the file the inventory resolves for ``analysis_id``."""
        return next(r.sha256 for r in read_inventory(self.fixture.inventory_path) if r.analysis_id == analysis_id)

    def directions(self, *rows: tuple[str, str]) -> Path:
        """A ``direction_checks`` row per ``(analysis_id, outcome)``, bound to the file each resolves (ADR 0046 §8)."""
        lines = []
        for analysis_id, outcome in rows:
            compared = ("", "", "") if outcome == "none_exists" else (
                "GCST90099999", "230000", "-0.92" if outcome == "failed" else "0.61")
            lines.append("\t".join((analysis_id, self.sha256_of(analysis_id), *compared, outcome, "",
                                    "#640 (fixture)", "reviewed")) + "\n")
        return self.policy("direction_checks", DIRECTIONS_HEADER, "".join(lines))

    def derived(self) -> dict:
        config = load_candidate_configuration(self.fixture.config_path, REPO_ROOT)
        rows = read_inventory(self.fixture.inventory_path)
        metadata = read_analysis_metadata(self.fixture.provenance_path,
                                          (row.analysis_id for row in rows if row.ready))
        manifest = derive_resolver_manifest(rows, config, metadata)
        render_resolver_manifest(manifest)  # where a row that may not be resolved refuses
        return {row.analysis_id: row for row in manifest}

    def receipt(self) -> dict:
        return json.loads((self.fixture.work_root / STORE_ID / "resolver" / "resolution_receipt.json").read_text())

    def again(self) -> None:
        """Clear the emitted bundle and the run's Work Root, keeping the Resolution Area."""
        shutil.rmtree(self.fixture.registry_root / STORE_ID)
        shutil.rmtree(self.fixture.work_root / STORE_ID)

    def run(self) -> tuple[dict[str, dict[str, str]], list[str], list[dict[str, str]]]:
        """The emitted ``analyses.tsv`` by id, the resolver manifest's header and its rows."""
        result = _run_cli(self.fixture)
        if result.returncode != 0:
            raise AssertionError(result.stderr + result.stdout)
        analyses = {r["analysis_id"]: r for r in _read_tsv(self.fixture.registry_root / STORE_ID / "analyses.tsv")}
        manifest = self.fixture.work_root / STORE_ID / "resolver" / "analyses.tsv"
        with manifest.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            return analyses, list(reader.fieldnames or ()), list(reader)


def _rescaled(held: dict[str, str], target: str, counts: tuple[str, str]) -> dict[str, str]:
    """What ``rescale-effects`` writes over a held row for a log scale (engine ``_judged``)."""
    after = {key: held[key] for key in SCALE_COLUMNS}
    after.update(n_cases=counts[0], n_controls=counts[1], stored_effect_scale=target,
                 original_effect_scale=target, original_sd="", original_sd_method="binary_trait")
    if held["sample_size_kind"] in ("", "total"):
        after["sample_size_kind"] = "case_control"
    return after


class EffectScaleDecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="effect-scale-decisions-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def fixture(self, name: str = "f", **kwargs) -> DecisionFixture:
        return DecisionFixture(self.root / name, **kwargs)

    # -- one fixture per decision kind -------------------------------------------------

    def test_undo_sd_builds_log_odds_with_no_sd_as_the_rescale_left_the_published_row(self) -> None:
        decided = self.fixture()
        held, _, _ = decided.run()
        decided.again()
        decided.decide("GCST90000002\tlog_or\t\t300\t5700\tPMID 1\tPLINK logistic; counts estimated from SE\n")
        analyses, _, manifest = decided.run()
        request = {r["analysis_id"]: r for r in manifest}["GCST90000002"]
        self.assertEqual((request["stored_effect_scale"], request["original_sd_method"], request["sample_size"]),
                         ("log_or", "binary_trait", "6000"))
        row = analyses["GCST90000002"]
        self.assertEqual(held["GCST90000002"]["stored_effect_scale"], "sd")
        self.assertNotEqual(held["GCST90000002"]["original_sd"], "")
        self.assertEqual({k: row[k] for k in SCALE_COLUMNS},
                         _rescaled(held["GCST90000002"], "log_or", ("300", "5700")))
        self.assertEqual(row["sample_size"], held["GCST90000002"]["sample_size"])
        self.assertEqual(row["exclude_from_build"], "")
        # Every other Analysis is emitted as it was.
        for analysis_id, other in held.items():
            if analysis_id != "GCST90000002":
                self.assertEqual(analyses[analysis_id], other, analysis_id)

    def test_linear_0_1_needs_its_repaired_copy_and_builds_log_odds_with_the_decided_counts(self) -> None:
        decided = self.fixture(repairs={"GCST90000004": "linear_0_1"},
                               parameters={"GCST90000004": {"case_fraction": 3000 / 8000}})
        decided.decide("GCST90000004\tlog_or\tlinear_0_1\t3000\t5000\tPMID 2\tBOLT-LMM on 0/1\n")
        analyses, _, manifest = decided.run()
        request = {r["analysis_id"]: r for r in manifest}["GCST90000004"]
        self.assertEqual((request["stored_effect_scale"], request["original_sd_method"]), ("log_or", "binary_trait"))
        row = analyses["GCST90000004"]
        self.assertEqual((row["n_cases"], row["n_controls"], row["sample_size"], row["sample_size_kind"]),
                         ("3000", "5000", "8000", "case_control"))
        # The bundle records the copy it reads, which is what lets a forced rebuild of a release that
        # `rescale-effects` corrected by linear_0_1 through (amendment._rescaled_releases).
        root = decided.fixture.registry_root / STORE_ID
        repairs = _read_tsv(root / amendment.SOURCE_REPAIRS_SIDECAR)
        self.assertEqual([(r["analysis_id"], r["repair"], r["sha256"], json.loads(r["parameters"])) for r in repairs],
                         [("GCST90000004", "linear_0_1", row["checksum"], {"case_fraction": 0.375})])
        self.assertNotEqual(repairs[0]["original_sha256"], row["checksum"])
        record = yaml.safe_load((root / "validation.yaml").read_text()) or {}
        record["effect_scale_corrections"] = [{"release_id": "R1", "table": {"path": "t.tsv"}, "rescaled": [
            {"analysis_id": "GCST90000004", "basis": "linear_0_1", "factor": 4.0,
             "to": {k: row[k] for k in SCALE_COLUMNS if k in row}}]}]
        (root / "validation.yaml").write_text(yaml.safe_dump(record))
        self.assertEqual(amendment._rescaled_releases(bundle.load(STORE_ID, registry_root=decided.fixture.registry_root)), [])
        (root / amendment.SOURCE_REPAIRS_SIDECAR).unlink()
        self.assertIn("names no linear_0_1 copy", " ".join(
            amendment._rescaled_releases(bundle.load(STORE_ID, registry_root=decided.fixture.registry_root))))

    def test_each_source_repair_keeps_the_decided_scale_and_its_tier(self) -> None:
        cases = (
            ("se_from_p", "GCST90000001", "sd\tse_from_p\t\t", ("sd", "estimated_from_source_maf")),
            ("se_from_p_single_cohort", "GCST90000004", "log_or\tse_from_p_single_cohort\t\t",
             ("log_or", "binary_trait")),
            ("neff_z_to_log_or", "GCST90000004", "log_or\tneff_z_to_log_or\t4000\t4000",
             ("log_or", "binary_trait")),
            ("per_genotype_sd", "GCST90000002", "sd\tper_genotype_sd\t\t", ("sd", "estimated_from_source_maf")),
            ("or_to_log_or", "GCST90000004", "log_or\tor_to_log_or\t\t", ("log_or", "binary_trait")),
        )
        parameters = {"neff_z_to_log_or": {"case_fraction": 0.5, "neff_expected": 8000.0}}
        for repair, analysis_id, cells, expected in cases:
            with self.subTest(repair=repair):
                decided = self.fixture(repair, repairs={analysis_id: repair},
                                       parameters={analysis_id: parameters[repair]} if repair in parameters else None)
                decided.decide(f"{analysis_id}\t{cells}\tPMID 3\treviewed\n")
                analyses, _, manifest = decided.run()
                request = {r["analysis_id"]: r for r in manifest}[analysis_id]
                self.assertEqual((request["stored_effect_scale"], request["original_sd_method"]), expected)
                self.assertEqual(analyses[analysis_id]["stored_effect_scale"], expected[0])
                self.assertEqual(analyses[analysis_id]["exclude_from_build"], "")

    def test_z_to_beta_is_stored_in_sd_units_no_estimated_sd_divides_again(self) -> None:
        decided = self.fixture(repairs={"GCST90000002": "z_to_beta"})
        decided.decide("GCST90000002\tsd\tz_to_beta\t\t\tPMID 4\tZ-score meta-analysis; converted with each row's p and n\n")
        analyses, _, manifest = decided.run()
        request = {r["analysis_id"]: r for r in manifest}["GCST90000002"]
        # beta = z/sqrt(2p(1-p)(n+z^2)) is per SD of the trait already: the engine divides by no SD.
        self.assertEqual((request["stored_effect_scale"], request["original_sd_method"]), ("sd", "declared_standardised"))
        row = analyses["GCST90000002"]
        # Its study design's tier would estimate an SD and divide by it.
        self.assertEqual(analyses["GCST90000001"]["original_sd_method"], "estimated_from_source_maf")
        # The source gave Z-scores, and says so; the standardisation is the repair's (source_repairs.tsv).
        self.assertEqual((row["stored_effect_scale"], row["original_effect_scale"], row["original_sd"],
                          row["original_sd_method"]), ("sd", "z_score", "", "declared_standardised"))
        repairs = _read_tsv(decided.fixture.registry_root / STORE_ID / amendment.SOURCE_REPAIRS_SIDECAR)
        self.assertEqual([(r["analysis_id"], r["repair"], r["fault"]) for r in repairs],
                         [("GCST90000002", "z_to_beta", "effect_is_a_z_score")])

        # A source already per SD of the trait (GIANT's BMI, #647): a reviewed row says so, study by study,
        # and nothing is estimated or divided; its own unit is SD. Its genomic-control SEs imply an SD
        # far from 1, so the row states the implied SD it accepts, which must be the screen's for its bytes.
        decided.again()
        z_row = "GCST90000002\tsd\tz_to_beta\t\t\tPMID 4\tZ-score meta-analysis\t\t\n"
        giant = "GCST90000001\tsd\t\t\t\tPMID 25673413\tinverse-normal residuals; slope 0.99 on UKB per-SD\tdeclared_standardised\t{}\n"
        sha = decided.sha256_of("GCST90000001")
        for implied, stated, why in (
            ("1.04", "", None),
            ("1.517", "", r"implied SD 1\.517, outside \(0\.9, 1\.1\).*state it in implied_sd"),
            ("1.517", "1.3", r"states implied_sd 1\.3, but the screen measured 1\.517 for its bytes"),
            ("1.517", "1.52", None),
            ("", "", r"the effect-scale screen measured no implied SD for its bytes"),
        ):
            with self.subTest(implied=implied, stated=stated):
                self.screened(decided, "GCST90000001", implied_sd=implied)
                decided.policy("effect_scale_decisions", DECLARED_HEADER, z_row + giant.format(stated))
                if why is not None:
                    with self.assertRaisesRegex(CandidateError, why):
                        decided.derived()
                    continue
                self.assertEqual(decided.derived()["GCST90000001"].original_sd_method, "declared_standardised")
        self.screened(decided, "GCST90000001", checksum="0" * 64)
        with self.assertRaisesRegex(CandidateError, f"the screen read other bytes .*not {sha}"):
            decided.derived()
        # The screen measures at the recorded total; a reviewed total moves the SD the run would divide by
        # as its square root, so a stated value is held to that (Randall's studies, #647).
        recorded = next(int(r.sample_size) for r in read_inventory(decided.fixture.inventory_path)
                        if r.analysis_id == "GCST90000001")
        self.screened(decided, "GCST90000001", checksum=sha, implied_sd="1.517")
        decided.policy("sample_size_overrides", "analysis_id\tsample_size\tsource\treason\n",
                       f"GCST90000001\t{recorded // 4}\towner (fixture)\tthe file's largest n\n")
        at_override = 1.517 * ((recorded // 4) / recorded) ** 0.5
        decided.policy("effect_scale_decisions", DECLARED_HEADER, z_row + giant.format("1.52"))
        with self.assertRaisesRegex(CandidateError, rf"states implied_sd 1\.52, but the screen measured "
                                                    rf"{at_override:.4g} for its bytes at the total {recorded // 4}"):
            decided.derived()
        decided.policy("effect_scale_decisions", DECLARED_HEADER, z_row + giant.format(f"{at_override:.3g}"))
        self.assertEqual(decided.derived()["GCST90000001"].original_sd_method, "declared_standardised")
        decided.policy("sample_size_overrides", "analysis_id\tsample_size\tsource\treason\n", "")
        self.screened(decided, "GCST90000001", checksum=sha, implied_sd="1.517")
        decided.policy("effect_scale_decisions", DECLARED_HEADER, z_row + giant.format("1.52"))
        analyses, _, manifest = decided.run()
        request = {r["analysis_id"]: r for r in manifest}["GCST90000001"]
        self.assertEqual((request["stored_effect_scale"], request["original_sd_method"]), ("sd", "declared_standardised"))
        row = analyses["GCST90000001"]
        self.assertEqual((row["stored_effect_scale"], row["original_effect_scale"], row["original_sd"],
                          row["original_sd_method"]), ("sd", "sd", "", "declared_standardised"))
        # The SD record says who declared it, and what its SEs imply, which no build divides by.
        sd = {r["analysis_id"]: r for r in _read_tsv(decided.fixture.registry_root / STORE_ID / "sidecars"
                                                     / "sd_estimation.tsv")}["GCST90000001"]
        self.assertEqual((sd["status"], sd["original_sd"], sd["original_sd_method"]),
                         ("skipped", "", "declared_standardised"))
        self.assertEqual(sd["sd_notes"], "already per SD of the trait, as release_policy.effect_scale_decisions "
                                         "declares (PMID 25673413); its SEs imply 1.52, which nothing divides by")

    def test_the_decisions_are_recorded_in_the_receipt_contract_not_the_settings_digest(self) -> None:
        decided = self.fixture()
        decided.run()
        receipts = [decided.receipt()]
        decided.again()
        decided.decide("GCST90000002\tlog_or\t\t300\t5700\tPMID 1\tcounts estimated\n")
        decided.run()
        receipts.append(decided.receipt())
        self.assertNotIn("effect_scale_decisions", receipts[0]["contract"])
        self.assertEqual(receipts[1]["contract"]["effect_scale_decisions"]["GCST90000002"]["scale"], "log_or")
        # A row without the optional columns (#647) is recorded as before they existed, so a receipt the
        # running preparation already wrote still matches the contract a later run recomputes.
        self.assertEqual(set(receipts[1]["contract"]["effect_scale_decisions"]["GCST90000002"]),
                         {"scale", "repair", "n_cases", "n_controls", "source", "reason"})
        # The routing key is the settings', so the Resolution Area's checkpoint is the same, and
        # only the decided Analysis's fingerprint changes.
        self.assertEqual(*(r["resolver"]["settings_digest"] for r in receipts))
        digests = [{a: json.loads((Path(r["resolution_area"]) / e["record"]).read_text())["fingerprints"]
                    ["fingerprint_digest"] for a, e in r["records"].items()} for r in receipts]
        self.assertEqual({a for a in digests[0] if digests[0][a] != digests[1][a]}, {"GCST90000002"})

    # -- the owner's removals ------------------------------------------------------------

    def test_a_reviewed_exclusion_takes_an_analysis_out_with_its_reason_and_source(self) -> None:
        """The owner's removals are enforced in generation, whatever the record says: a joint test
        whose hits the engine never measures goes as surely as one it measured (#643)."""
        removed = self.fixture()
        held, _, _ = removed.run()
        removed.again()
        removed.policy("reviewed_exclusions", EXCLUSIONS_HEADER,
                       "GCST90000001\tPMID 7; owner review, 27 December 2026\tremove: effects aren't per allele\n")
        analyses, _, _ = removed.run()
        row = analyses["GCST90000001"]
        self.assertEqual(held["GCST90000001"]["exclude_from_build"], "")
        self.assertEqual(row["exclude_from_build"], "true")
        self.assertIn("reviewed_exclusion", row["inclusion_reason"])
        excluded = {r["analysis_id"]: r for r in _read_tsv(removed.fixture.registry_root / STORE_ID
                                                           / "sidecars/exclusions.tsv")}["GCST90000001"]
        self.assertEqual((excluded["reason"], excluded["category"]), ("reviewed_exclusion", "review"))
        self.assertIn("remove: effects aren't per allele (PMID 7; owner review", excluded["detail"])
        self.assertEqual(removed.receipt()["contract"]["reviewed_exclusions"]["GCST90000001"]["source"],
                         "PMID 7; owner review, 27 December 2026")
        for analysis_id, other in held.items():
            if analysis_id != "GCST90000001":
                self.assertEqual(analyses[analysis_id], other, analysis_id)

    def test_an_analysis_removed_and_decided_otherwise_is_refused(self) -> None:
        for key, header, row in (
            ("effect_scale_decisions", DECISIONS_HEADER, "GCST90000002\tlog_or\t\t300\t5700\tPMID 1\tr\n"),
            ("hits_decisions", "analysis_id\tsource\treason\n", "GCST90000002\tPMID 1\tr\n"),
        ):
            with self.subTest(table=key):
                both = self.fixture(key)
                both.policy(key, header, row)
                both.policy("reviewed_exclusions", EXCLUSIONS_HEADER, "GCST90000002\tPMID 1\tremove\n")
                with self.assertRaisesRegex(CandidateError,
                                            rf"GCST90000002.*reviewed_exclusions.*release_policy.{key}"):
                    both.derived()

    # -- hits disagreements --------------------------------------------------------------

    def test_an_unreviewed_hits_disagreement_is_held_with_its_counts_and_a_decision_admits_it(self) -> None:
        outcomes = {"GCST90000002": {"sd": 0.8, "sd_dispersion": 0.05, "hits_disagree": True}}
        held = self.fixture("held", outcomes=outcomes)
        analyses, _, _ = held.run()
        row = analyses["GCST90000002"]
        self.assertEqual(row["exclude_from_build"], "true")
        self.assertIn("hits_disagree_unreviewed", row["inclusion_reason"])
        for count in ("n_hits_z=4610", "n_hits_p=596", "n_z_only_far=4014", "n_p_only_far=0"):
            self.assertIn(count, row["inclusion_reason"])
        exclusions = {r["analysis_id"]: r for r in _read_tsv(held.fixture.registry_root / STORE_ID
                                                              / "sidecars/exclusions.tsv")}
        self.assertEqual((exclusions["GCST90000002"]["reason"], exclusions["GCST90000002"]["category"]),
                         ("hits_disagree_unreviewed", "resolution"))
        admitted = self.fixture("admitted", outcomes=outcomes)
        admitted.policy("hits_decisions", "analysis_id\tsource\treason\n",
                        "GCST90000002\tPMID 4\tP is a saddlepoint test; the Wald beta/SE is right\n")
        analyses, _, _ = admitted.run()
        self.assertEqual(analyses["GCST90000002"]["exclude_from_build"], "")
        quiet = self.fixture("quiet", outcomes={"GCST90000002": {"sd": 0.8, "sd_dispersion": 0.05,
                                                                 "hits_disagree": False}})
        analyses, _, _ = quiet.run()
        self.assertEqual(analyses["GCST90000002"]["exclude_from_build"], "")

    def test_a_record_without_hits_counts_is_held_as_not_measured_unless_published_on_it(self) -> None:
        """Not measured is never a pass (#643), whatever build wrote the record and whatever a hits
        decision says: an Analysis new to the Store is held, an older engine's record included. Only
        the record the published Analysis was admitted on stands without the counts."""
        unmeasured = {"sd": 0.8, "sd_dispersion": 0.05, "hits_measured": False}
        for name, outcome, decided in (("fresh", unmeasured, False), ("decided", unmeasured, True),
                                       ("older", {**unmeasured, "opengwasdb_version": "0.14.1"}, False),
                                       ("null", {"sd": 0.8, "sd_dispersion": 0.05, "hits_disagree": None}, False)):
            with self.subTest(name=name):
                held = self.fixture(name, outcomes={"GCST90000002": outcome})
                if decided:
                    held.policy("hits_decisions", "analysis_id\tsource\treason\n", "GCST90000002\tPMID 4\tr\n")
                analyses, _, _ = held.run()
                row = analyses["GCST90000002"]
                self.assertEqual(row["exclude_from_build"], "true")
                self.assertIn("hits_not_measured", row["inclusion_reason"])
                self.assertIn("new to the Store", row["inclusion_reason"])
                self.assertIn(f"opengwasdb {outcome.get('opengwasdb_version', TOOL_VERSION)}", row["inclusion_reason"])
                exclusions = {r["analysis_id"]: r for r in _read_tsv(held.fixture.registry_root / STORE_ID
                                                                      / "sidecars/exclusions.tsv")}
                self.assertEqual((exclusions["GCST90000002"]["reason"], exclusions["GCST90000002"]["category"]),
                                 ("hits_not_measured", "resolution"))
                self.assertEqual({a for a, r in analyses.items() if "hits_not_measured" in r["inclusion_reason"]},
                                 {"GCST90000002"})

    def test_the_published_record_of_each_admitted_analysis_is_read_from_its_receipt(self) -> None:
        """admitted_fingerprints: each Analysis the registered Store admits, and the fingerprint of the
        record its receipt names; none for an excluded one, and none from a receipt whose bytes moved."""
        from manifest_generation.generate_candidate import admitted_fingerprints

        published = self.fixture("published")
        analyses, _, _ = published.run()
        registry = published.fixture.registry_root
        release = yaml.safe_load((registry / STORE_ID / "release.yaml").read_text())
        receipt_path = Path(release["source_snapshot"]["resolver_receipt"])
        receipt = json.loads(receipt_path.read_text())
        admitted = {a for a, r in analyses.items() if r["exclude_from_build"] != "true"}
        self.assertTrue(admitted and admitted != set(analyses))
        self.assertEqual(admitted_fingerprints(STORE_ID, registry),
                         {a: receipt["records"][a]["fingerprint_digest"] for a in admitted})
        self.assertEqual(admitted_fingerprints("OGS-99999", registry), {})
        receipt_path.write_text(receipt_path.read_text() + "\n")
        self.assertEqual(admitted_fingerprints(STORE_ID, registry), {})

    # -- the LD panel's frequencies --------------------------------------------------------

    def test_a_panel_filled_source_is_resolved_and_emitted_as_the_panels(self) -> None:
        panel = self.fixture(panel=("GCST90000001", "GCST90000004"))
        panel.directions(("GCST90000001", "none_exists"), ("GCST90000004", "passed"))
        analyses, header, manifest = panel.run()
        self.assertEqual(header, [*RESOLVER_MANIFEST_COLUMNS, *PANEL_RESOLVER_COLUMNS])
        requests = {r["analysis_id"]: r for r in manifest}
        quantitative, case_control, study = (requests[a] for a in ("GCST90000001", "GCST90000004", "GCST90000002"))
        self.assertEqual((quantitative["eaf_source"], quantitative["assigned_ancestry"],
                          quantitative["original_sd_method"], quantitative["maf_threshold"]),
                         ("reference_panel", "EUR", "estimated_from_reference_maf", "0.01"))
        self.assertEqual((case_control["eaf_source"], case_control["original_sd_method"]),
                         ("reference_panel", "binary_trait"))
        self.assertEqual((study["eaf_source"], study["assigned_ancestry"], study["original_sd_method"]),
                         ("", "", "estimated_from_source_maf"))
        row = analyses["GCST90000001"]
        self.assertEqual((row["eaf_source"], row["assigned_ancestry"], row["ancestry_assignment_method"],
                          row["original_sd_method"], row["exclude_from_build"]),
                         ("reference_panel", "EUR", "source_trusted_no_af", "estimated_from_reference_maf", ""))
        self.assertEqual(analyses["GCST90000002"]["eaf_source"], "")
        self.assertEqual(analyses["GCST90000002"]["ancestry_assignment_method"], "af_assigned")
        ancestry = {r["analysis_id"]: r for r in _read_tsv(panel.fixture.registry_root / STORE_ID
                                                            / "sidecars/ancestry.tsv")}
        self.assertEqual(ancestry["GCST90000001"]["gate_reason"], "panel_frequencies")

    def test_a_panel_filled_direction_is_its_reviewed_comparisons_and_no_comparison_holds_it(self) -> None:
        """ADR 0046 §8 (#643 final review): the engine marks every panel-filled Analysis ``unverified``,
        and the re-admission used to take that as a pass. Now a reviewed row for the file it is read
        from decides: an agreeing comparison passes, ``none_exists`` admits it ``unverified``, a
        contradiction is ``orientation_failure``, and no row, or a row for other bytes, holds it."""
        panel = self.fixture(panel=("GCST90000001", "GCST90000002", "GCST90000004"))
        path = panel.directions(("GCST90000001", "passed"), ("GCST90000002", "none_exists"),
                                ("GCST90000004", "failed"))
        analyses, _, _ = panel.run()
        registry = panel.fixture.registry_root / STORE_ID / "sidecars"
        exclusions = {r["analysis_id"]: r for r in _read_tsv(registry / "exclusions.tsv")}
        ancestry = {r["analysis_id"]: r for r in _read_tsv(registry / "ancestry.tsv")}
        checks = {r["analysis_id"]: r for r in _read_tsv(registry / "quality_checks.tsv")}
        self.assertEqual([analyses[a]["exclude_from_build"] for a in ("GCST90000001", "GCST90000002")], ["", ""])
        self.assertEqual((ancestry["GCST90000001"]["eaf_orientation"], ancestry["GCST90000001"]["eaf_orientation_r"]),
                         ("passed", "0.61"))
        self.assertEqual(ancestry["GCST90000002"]["eaf_orientation"], "unverified")
        self.assertEqual(checks["GCST90000002"]["eaf_orientation"], "passed")
        self.assertEqual(analyses["GCST90000004"]["exclude_from_build"], "true")
        self.assertEqual(exclusions["GCST90000004"]["reason"], "orientation_failure")
        self.assertIn("compared with GCST90099999 at 230000 variants, r=-0.92", exclusions["GCST90000004"]["detail"])
        self.assertEqual(ancestry["GCST90000004"]["eaf_orientation"], "failed")

        # No row for the file it reads: a row for other bytes, and no row at all, hold it.
        path.write_text(path.read_text().replace(panel.sha256_of("GCST90000001"), "0" * 64), encoding="utf-8")
        lines = path.read_text().splitlines(keepends=True)
        path.write_text("".join(l for l in lines if not l.startswith("GCST90000002")), encoding="utf-8")
        panel.again()
        analyses, _, _ = panel.run()
        exclusions = {r["analysis_id"]: r for r in _read_tsv(registry / "exclusions.tsv")}
        for analysis_id, why in (("GCST90000001", "is for 0000"), ("GCST90000002", "no release_policy.direction_checks row")):
            self.assertEqual(analyses[analysis_id]["exclude_from_build"], "true")
            self.assertEqual(exclusions[analysis_id]["reason"], "orientation_unreviewed")
            self.assertIn(why, exclusions[analysis_id]["detail"])
        # A study's own frequencies are the engine's to test: the table is never read for them.
        self.assertEqual(analyses["GCST90000003"]["eaf_source"], "")

    # -- a scale verdict before resolution --------------------------------------------------

    def screened(self, panel: DecisionFixture, target: str, **cells: str) -> None:
        """Edit ``target``'s row of the fixture's effect-scale screen."""
        path = panel.fixture.root / "effect-scale-screen.tsv"
        rows = _read_tsv(path)
        for row in rows:
            if row["analysis_id"] == target:
                row.update(cells)
        columns = list(dict.fromkeys(c for row in rows for c in row))  # a column the edit adds, too
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, columns, delimiter="\t", lineterminator="\n", restval="")
            writer.writeheader()
            writer.writerows(rows)

    def test_a_new_source_is_resolved_only_on_a_screen_pass_for_its_bytes_or_a_reviewed_scale(self) -> None:
        """ADR 0046 §9 (#643 final review): the filled GCST90000512, which the screen held as log odds and
        the config declares ``sd``, was prepared for resolution as ``sd``. Each way a verdict can be
        missing refuses the row; a reviewed decision or the Store's published record admits it."""
        panel = self.fixture()
        self.assertIn("GCST90000001", panel.derived())
        sha = panel.sha256_of("GCST90000001")
        for cells, why in (
            (dict(measured_status="hold"), "the screen measured 'hold', not 'pass'"),
            # A decision the screen was given (`--decisions`) is no verdict of the file's (F2 review):
            (dict(scale_status="pass", measured_status="hold"), "the screen measured 'hold', not 'pass'"),
            (dict(checksum="0" * 64), f"the screen read other bytes \\(0{{64}}\\), not {sha}"),
            (dict(declared_scale="log_or"), "the screen tested 'log_or', not 'sd'"),
            (dict(analysis_id="GCST90000999"), "the effect-scale screen has no row for it"),
        ):
            with self.subTest(why=why):
                self.screened(panel, "GCST90000001", **cells)
                with self.assertRaisesRegex(CandidateError, r"GCST90000001: no scale verdict for its declared "
                                                            rf"'sd' before it is resolved: {why}"):
                    panel.derived()
                self.screened(panel, cells.get("analysis_id", "GCST90000001"), analysis_id="GCST90000001",
                              checksum=sha, declared_scale="sd", scale_status="pass", measured_status="pass")
        self.screened(panel, "GCST90000001", scale_status="hold", measured_status="hold")
        # A reviewed scale decides it, whatever the screen said.
        panel.decide("GCST90000001\tlog_or\t\t1000\t9000\tPMID 1\tthe paper's logistic model\n")
        self.assertEqual(panel.derived()["GCST90000001"].stored_effect_scale, "log_or")
        # A screen rewritten by `--decisions` still says what it measured.
        screened = effect_scale_screen.apply_decision(
            effect_scale_screen.Screened(**{**{f.name: "" for f in fields(effect_scale_screen.Screened)},
                                            "analysis_id": "GCST90000001", "declared_scale": "sd",
                                            "status": "hold", "scale_status": "hold"}),
            {"analysis_id": "GCST90000001", "scale": "sd", "source": "#643", "reason": "superseded"})
        self.assertEqual((screened.scale_status, screened.measured_status), ("pass", "hold"))
        # So does the Store's published row, while the file and scale are the ones it was published from.
        panel.decide("")
        config = load_candidate_configuration(panel.fixture.config_path, REPO_ROOT)
        rows = read_inventory(panel.fixture.inventory_path)
        metadata = read_analysis_metadata(panel.fixture.provenance_path, (r.analysis_id for r in rows if r.ready))
        for published, refused in (({"GCST90000001": (sha, "sd")}, False), ({"GCST90000001": (sha, "log_or")}, True),
                                   ({"GCST90000001": ("1" * 64, "sd")}, True)):
            with self.subTest(published=published):
                manifest = derive_resolver_manifest(rows, config, metadata, published=published)
                refusal = next(r.refusal for r in manifest if r.analysis_id == "GCST90000001")
                self.assertEqual(bool(refusal), refused, refusal)
        # A Candidate Bundle the generator itself emitted has published nothing: preparing again with no
        # screen row for its file is refused, as it is against an empty registry (#643 F2 review).
        self.screened(panel, "GCST90000001", scale_status="pass", measured_status="pass")
        panel.run()
        self.screened(panel, "GCST90000001", analysis_id="GCST90000999")
        prepared = _run_cli(panel.fixture, "--stage", "prepare")
        self.assertNotEqual(prepared.returncode, 0)
        self.assertIn("GCST90000001: no scale verdict for its declared 'sd'", prepared.stderr)

    def test_a_file_whose_n_the_screen_flags_is_held_until_a_reviewed_row_settles_it(self) -> None:
        """#647: the MZ twin studies record individuals where the file counts pairs, and nothing held
        them. A flag for the bytes resolved holds a new Analysis; a corrected total or the file's n set
        aside settles it; a flag for other bytes, or a published Analysis's file, does not hold it."""
        panel = self.fixture()
        sha = panel.sha256_of("GCST90000001")
        flagged = dict(n_status="flag", n_reason="the file's largest n, 13150, differs from the recorded total 30717")
        self.screened(panel, "GCST90000001", **flagged)
        with self.assertRaisesRegex(CandidateError, r"GCST90000001: the effect-scale screen flags its file's n "
                                                    r"against its recorded total \(the file's largest n, 13150"):
            panel.derived()
        panel.policy("sample_size_column_exclusions", "analysis_id\treason\n",
                     "GCST90000001\tits n is another sample's (fixture)\n")
        self.assertIn("GCST90000001", panel.derived())
        panel.policy("sample_size_column_exclusions", "analysis_id\treason\n", "")
        panel.policy("sample_size_overrides", "analysis_id\tsample_size\tsource\treason\n",
                     "GCST90000001\t13150\towner (fixture)\tthe file counts pairs\n")
        self.assertEqual(panel.derived()["GCST90000001"].sample_size, "13150")
        panel.policy("sample_size_overrides", "analysis_id\tsample_size\tsource\treason\n", "")
        # Looked at, and both are right (ieu-b-40, GCST002216): a confirmation for these bytes settles
        # the flag and changes no number; one for other bytes does not (#647 review).
        confirmations = "analysis_id\tsource_sha256\tsource\treason\n"
        panel.policy("sample_size_confirmations", confirmations,
                     f"GCST90000001\t{'0' * 64}\towner (fixture)\tthe extra cohorts' rows\n")
        with self.assertRaisesRegex(CandidateError, "GCST90000001: the effect-scale screen flags its file's n"):
            panel.derived()
        panel.policy("sample_size_confirmations", confirmations,
                     f"GCST90000001\t{sha}\towner (fixture)\tthe extra cohorts' rows\n")
        self.assertEqual(panel.derived()["GCST90000001"].sample_size, "5000")
        panel.policy("sample_size_confirmations", confirmations, "")
        # A screen made before the check compared no n: a new Analysis waits for a current one.
        self.screened(panel, "GCST90000001", n_status="", n_reason="")
        with self.assertRaisesRegex(CandidateError, r"GCST90000001: the effect-scale screen's row for its file "
                                                    r"predates the check of its n against its recorded total"):
            panel.derived()
        self.screened(panel, "GCST90000001", checksum="0" * 64, scale_status="pass", measured_status="pass")
        config = load_candidate_configuration(panel.fixture.config_path, REPO_ROOT)
        rows = read_inventory(panel.fixture.inventory_path)
        metadata = read_analysis_metadata(panel.fixture.provenance_path, (r.analysis_id for r in rows if r.ready))
        manifest = derive_resolver_manifest(rows, config, metadata, published={"GCST90000001": (sha, "sd")})
        self.assertEqual(next(r.refusal for r in manifest if r.analysis_id == "GCST90000001"), "")

    def test_a_release_outside_the_scale_review_is_not_gated(self) -> None:
        """Only a release that names a scale table, a shared Hybrid or an Increment needs a verdict."""
        panel = self.fixture()
        document = yaml.safe_load(panel.fixture.config_path.read_text())
        del document["release_policy"]["effect_scale_screen"]
        panel.fixture.config_path.write_text(yaml.safe_dump(document))
        self.assertIn("GCST90000001", panel.derived())
        config = load_candidate_configuration(panel.fixture.config_path, REPO_ROOT)
        rows = read_inventory(panel.fixture.inventory_path)
        metadata = read_analysis_metadata(panel.fixture.provenance_path, (r.analysis_id for r in rows if r.ready))
        manifest = derive_resolver_manifest(rows, config, metadata, adds_to_store=True)
        self.assertIn("the release names no effect-scale screen",
                      next(r.refusal for r in manifest if r.analysis_id == "GCST90000001"))

    def test_agreement_with_a_related_trait_only_is_admitted_unverified(self) -> None:
        """A comparison that agrees with a related trait, not the same one, is neither ``passed`` nor
        ``none_exists``: ``related_only`` admits it ``unverified`` and says so (#643)."""
        panel = self.fixture(panel=("GCST90000001",))
        panel.directions(("GCST90000001", "related_only"))
        analyses, _, _ = panel.run()
        registry = panel.fixture.registry_root / STORE_ID / "sidecars"
        ancestry = {r["analysis_id"]: r for r in _read_tsv(registry / "ancestry.tsv")}["GCST90000001"]
        checks = {r["analysis_id"]: r for r in _read_tsv(registry / "quality_checks.tsv")}["GCST90000001"]
        self.assertEqual(analyses["GCST90000001"]["exclude_from_build"], "")
        self.assertEqual((ancestry["eaf_orientation"], ancestry["eaf_orientation_r"]), ("unverified", "0.61"))
        self.assertIn("agrees only with a related trait, GCST90099999", ancestry["ancestry_notes"])
        self.assertEqual(checks["eaf_orientation"], "passed")

    def test_a_direction_check_that_cannot_stand_is_refused_by_row(self) -> None:
        sha = "a" * 64
        for number, (row, why) in enumerate((
            (f"GCST90000001\t{sha}\t\t\t\tpassed\t\t#640\tr", "names what it compared with"),
            (f"GCST90000001\t{sha}\tGCST1\t5\t\tunsure\t\t#640\tr", "outcome must be one of"),
            (f"GCST90000001\t{sha}\tGCST1\t5\t0.3\tnone_exists\t\t#640\tr", "none_exists compares with nothing"),
            (f"GCST90000001\tabc\tGCST1\t5\t0.3\tpassed\t\t#640\tr", "source_sha256 must be"),
            (f"GCST90000001\t{sha}\tGCST1\t5\t-1.3\tfailed\t\t#640\tr", r"correlation must be in \[-1, 1\]"),
            (f"GCST90000001\t{sha}\tGCST1\t5\t\trelated_only\t\t#640\tr", "related_only comparison gives its correlation"),
            (f"GCST90000001\t{sha}\tGCST1\t5\t-0.4\trelated_only\t\t#640\tagrees with depression",
             "negative_expected must be 'yes', and its reason say why"),
            # The prose is not read: "unexpected" holds "expected" (F2 review), and admitted it.
            (f"GCST90000001\t{sha}\tGCST1\t5\t-0.4\trelated_only\t\t#640\t"
             "Unexpected inverse correlation needs investigation", "negative_expected must be 'yes'"),
            (f"GCST90000001\t{sha}\tGCST1\t5\t-0.4\trelated_only\ttrue\t#640\tr",
             "negative_expected is 'yes' or blank, not 'true'"),
            (f"GCST90000001\t{sha}\tGCST1\t5\t0.4\trelated_only\tyes\t#640\tr",
             "negative_expected applies only to a related_only comparison with a negative correlation"),
            (f"GCST90000001\t{sha}\tGCST1\t5\t-0.4\tpassed\tyes\t#640\tr",
             "negative_expected applies only to a related_only comparison with a negative correlation"),
        )):
            with self.subTest(why=why):
                panel = self.fixture(f"row-{number}")
                panel.policy("direction_checks", DIRECTIONS_HEADER, row + "\n")
                with self.assertRaisesRegex(CandidateError, f"direction.*:2: GCST90000001: .*{why}"):
                    load_candidate_configuration(panel.fixture.config_path, REPO_ROOT)
        panel = self.fixture("inverse")
        panel.policy("direction_checks", DIRECTIONS_HEADER, f"GCST90000001\t{sha}\tGCST1\t5\t-0.4\trelated_only\t"
                     "yes\t#640\twell-being: an inverse relation to neuroticism\n")
        config = load_candidate_configuration(panel.fixture.config_path, REPO_ROOT)
        self.assertEqual(config.direction_checks["GCST90000001"].eaf_orientation, "unverified")

    def test_a_partly_filled_source_is_the_panels_and_keeps_the_ordinary_floor(self) -> None:
        """Some of its frequencies are the panel's, and the engine has two values, so it never claims
        the study's own: the publication's ancestry and the reference-MAF SD (#640). Only a file with no
        frequencies of its own takes the 1% floor (owner's decision, 27 December 2026; ADR 0046 §8)."""
        partly = self.fixture(panel=("GCST90000001", "GCST90000003"), fill_gaps=("GCST90000001",))
        partly.directions(("GCST90000001", "none_exists"))
        analyses, header, manifest = partly.run()
        self.assertEqual(header, [*RESOLVER_MANIFEST_COLUMNS, *PANEL_RESOLVER_COLUMNS])
        requests = {r["analysis_id"]: r for r in manifest}
        ordinary = requests["GCST90000002"]["maf_threshold"]
        self.assertNotEqual(ordinary, "0.01")
        request = requests["GCST90000001"]
        self.assertEqual((request["eaf_source"], request["assigned_ancestry"], request["original_sd_method"],
                          request["maf_threshold"]), ("reference_panel", "EUR", "estimated_from_reference_maf", ordinary))
        self.assertEqual(requests["GCST90000003"]["maf_threshold"], "0.01")
        row = analyses["GCST90000001"]
        self.assertEqual((row["eaf_source"], row["assigned_ancestry"], row["ancestry_assignment_method"],
                          row["maf_threshold"]), ("reference_panel", "EUR", "source_trusted_no_af", ordinary))

    def test_a_reviewed_override_may_raise_a_panel_floor_never_lower_it(self) -> None:
        """A wholly filled file keeps 1%, a partly filled one the ordinary floor (ADR 0046 §8)."""
        header = "analysis_id\tmaf_threshold\treason\n"
        cases = (("GCST90000003", "0.001", "0.01"), ("GCST90000001", "0.001", None))
        for analysis_id, lowered, panel_floor in cases:
            with self.subTest(analysis_id=analysis_id):
                filled = self.fixture(analysis_id, panel=("GCST90000001", "GCST90000003"), fill_gaps=("GCST90000001",))
                config = filled.fixture.config_path
                document = yaml.safe_load(config.read_text())
                document["defaults"]["maf_threshold"] = 0.005
                config.write_text(yaml.safe_dump(document))
                floor = panel_floor or filled.derived()["GCST90000002"].maf_threshold
                self.assertEqual(floor, panel_floor or "0.005")
                filled.policy("maf_threshold_overrides", header, f"{analysis_id}\t{lowered}\treviewed (fixture)\n")
                with self.assertRaisesRegex(CandidateError, rf"{analysis_id}: .*MAF floor of {lowered}, below "
                                                            rf"the {floor} its panel frequencies keep"):
                    filled.derived()
                filled.policy("maf_threshold_overrides", header, f"{analysis_id}\t0.05\treviewed (fixture)\n")
                self.assertEqual(filled.derived()[analysis_id].maf_threshold, "0.05")

    def test_a_repaired_copy_of_a_panel_filled_file_keeps_the_panel_marker(self) -> None:
        """The frequency record sits beside the filled original, so the marker follows the repair's
        lineage: the copy's checksum, its original's, and the record that names that one (#643)."""
        repaired = self.fixture(repairs={"GCST90000002": "per_genotype_sd"}, panel_original=("GCST90000002",))
        repaired.decide("GCST90000002\tsd\tper_genotype_sd\t\t\tPMID 3\treviewed\n")
        repaired.directions(("GCST90000002", "none_exists"))
        analyses, header, manifest = repaired.run()
        self.assertEqual(header, [*RESOLVER_MANIFEST_COLUMNS, *PANEL_RESOLVER_COLUMNS])
        request = {r["analysis_id"]: r for r in manifest}["GCST90000002"]
        self.assertEqual((request["eaf_source"], request["assigned_ancestry"], request["original_sd_method"],
                          request["maf_threshold"]), ("reference_panel", "EUR", "estimated_from_reference_maf", "0.01"))
        row = analyses["GCST90000002"]
        self.assertEqual((row["eaf_source"], row["ancestry_assignment_method"], row["original_sd_method"]),
                         ("reference_panel", "source_trusted_no_af", "estimated_from_reference_maf"))

    def test_a_panel_record_beside_the_original_that_names_other_bytes_is_refused(self) -> None:
        repaired = self.fixture(repairs={"GCST90000002": "per_genotype_sd"}, panel_original=("GCST90000002",))
        repaired.decide("GCST90000002\tsd\tper_genotype_sd\t\t\tPMID 3\treviewed\n")
        original = next((repaired.fixture.root).rglob("original/*.frequency.json"))
        record = json.loads(original.read_text())
        original.write_text(json.dumps({**record, "output_sha256": "f" * 64}))
        with self.assertRaisesRegex(CandidateError, r"GCST90000002.*names other bytes"):
            repaired.derived()

    def test_a_copy_repaired_with_other_counts_than_the_decision_is_refused(self) -> None:
        """GCST90029031's first copy took k = 0.414 where the approved counts give 0.121: its effects
        would be 56% too small under the reviewed counts (#643)."""
        cases = (
            ("linear_0_1", "GCST90000004", "3000\t5000", {"case_fraction": 0.413837911}, "case_fraction 0.413838"),
            ("linear_0_1", "GCST90000004", "3000\t5000", None, "records no repair parameters"),
            ("neff_z_to_log_or", "GCST90000004", "4000\t4000", {"case_fraction": 0.5, "neff_expected": 4000.0},
             "neff_expected 4000"),
        )
        for repair, analysis_id, counts, parameters, fragment in cases:
            with self.subTest(fragment=fragment):
                other = self.fixture(fragment.split()[0], repairs={analysis_id: repair},
                                     parameters={analysis_id: parameters} if parameters is not None else None)
                other.decide(f"{analysis_id}\tlog_or\t{repair}\t{counts}\tPMID 2\treviewed\n")
                with self.assertRaisesRegex(CandidateError, rf"{analysis_id}.*{fragment}"):
                    other.derived()

    # -- refusals --------------------------------------------------------------------------

    def test_a_decided_repair_the_acquisition_manifest_does_not_carry_is_refused(self) -> None:
        missing = self.fixture("missing")
        missing.decide("GCST90000004\tlog_or\tlinear_0_1\t3000\t5000\tPMID 2\tBOLT-LMM on 0/1\n")
        with self.assertRaisesRegex(CandidateError, r"GCST90000004.*linear_0_1.*carries no repair"):
            missing.derived()
        other = self.fixture("other", repairs={"GCST90000004": "se_from_p"})
        other.decide("GCST90000004\tlog_or\tlinear_0_1\t3000\t5000\tPMID 2\tBOLT-LMM on 0/1\n")
        with self.assertRaisesRegex(CandidateError, r"GCST90000004.*carries the repair se_from_p.*names linear_0_1"):
            other.derived()
        undecided = self.fixture("undecided", repairs={"GCST90000001": "se_from_p"})
        with self.assertRaisesRegex(CandidateError, r"GCST90000001.*se_from_p.*no release_policy"):
            undecided.derived()
        # Derived, it is only kept: a run that does not resolve it (an Increment's roster) is not refused.
        config = load_candidate_configuration(undecided.fixture.config_path, REPO_ROOT)
        rows = read_inventory(undecided.fixture.inventory_path)
        metadata = read_analysis_metadata(undecided.fixture.provenance_path, (r.analysis_id for r in rows if r.ready))
        manifest = derive_resolver_manifest(rows, config, metadata)
        render_resolver_manifest([row for row in manifest if row.analysis_id != "GCST90000001"])

    def test_a_decision_for_an_analysis_the_release_does_not_hold_is_refused(self) -> None:
        for key, header, row in (
            ("effect_scale_decisions", DECISIONS_HEADER, "GCST99999999\tlog_or\t\t\t\tPMID 1\tr\n"),
            ("hits_decisions", "analysis_id\tsource\treason\n", "GCST99999999\tPMID 1\tr\n"),
            ("reviewed_exclusions", EXCLUSIONS_HEADER, "GCST99999999\tPMID 1\tr\n"),
        ):
            with self.subTest(table=key):
                unknown = self.fixture(key)
                unknown.policy(key, header, row)
                with self.assertRaisesRegex(CandidateError, rf"GCST99999999: release_policy.{key}.*does not include"):
                    unknown.derived()

    def test_a_table_that_cannot_stand_is_refused_by_row(self) -> None:
        for rows, expected in (
            ("GCST90000004\tlinear_0_1\t\t\t\tPMID\tr\n", "scale must be one of"),
            ("GCST90000004\tlog_or\tround_it\t\t\tPMID\tr\n", "repair must be blank or one of"),
            ("GCST90000004\tsd\tlinear_0_1\t3\t5\tPMID\tr\n", "gives log odds, so its scale is log_or"),
            ("GCST90000004\tlog_or\tneff_z_to_log_or\t\t\tPMID\tr\n", "needs the case and control counts"),
            ("GCST90000004\tsd\tper_genotype_sd_standardised\t3\t5\tPMID\tr\n", "gives log odds"),
            ("GCST90000004\tlog_or\tper_genotype_sd_lmor\t\t\tPMID\tr\n", "needs the case and control counts"),
            ("GCST90000004\tlog_or\tz_to_beta\t\t\tPMID\tr\n", "z_to_beta gives SD units, so its scale is sd"),
            ("GCST90000004\tsd\tz_to_beta\t3\t5\tPMID\tr\n", "z_to_beta reads no case and control counts"),
            ("GCST90000004\tsd\tor_to_log_or\t\t\tPMID\tr\n", "or_to_log_or gives log odds, so its scale is log_or"),
            ("GCST90000004\tlog_or\t\t30\t\tPMID\tr\n", "both blank or both given"),
            ("GCST90000004\tlog_or\t\t0\t5\tPMID\tr\n", "n_cases must be a positive whole number"),
            ("GCST90000004\tlog_or\t\t\t\t\tr\n", "source must be non-empty"),
        ):
            with self.subTest(rows=rows):
                bad = self.fixture(f"bad{abs(hash(rows))}")
                bad.decide(rows)
                with self.assertRaisesRegex(CandidateError, expected):
                    load_candidate_configuration(bad.fixture.config_path, REPO_ROOT)
        # Already per SD (#647): only an SD scale with nothing repaired and no counts, study by study.
        for rows, expected in (
            ("GCST90000004\tlog_or\t\t\t\tPMID\tr\tdeclared_standardised\t\n", "already per SD of the trait, so its scale is sd"),
            ("GCST90000004\tsd\tse_from_p\t\t\tPMID\tr\tdeclared_standardised\t\n", "names no repair"),
            ("GCST90000004\tsd\t\t\t\tPMID\tr\testimated_from_source_maf\t\n", "original_sd_method must be blank or declared_standardised"),
            ("GCST90000004\tsd\t\t\t\tPMID\tr\t\t1.3\n", "implied_sd is stated only beside declared_standardised"),
            ("GCST90000004\tsd\t\t\t\tPMID\tr\tdeclared_standardised\tlarge\n", "implied_sd must be a positive number"),
            ("GCST90000004\tsd\t\t\t\tPMID\tr\tdeclared_standardised\n", "malformed effect scale decision row"),
        ):
            with self.subTest(rows=rows):
                bad = self.fixture(f"bad{abs(hash(rows))}")
                bad.policy("effect_scale_decisions", DECLARED_HEADER, rows)
                with self.assertRaisesRegex(CandidateError, expected):
                    load_candidate_configuration(bad.fixture.config_path, REPO_ROOT)

    def test_a_log_hazard_no_tier_stores_takes_what_the_rescale_writes(self) -> None:
        decided = self.fixture()
        held, _, _ = decided.run()
        decided.again()
        decided.decide("GCST90000002\tlog_hazard\t\t120\t5880\tPMID 5\tCox model\n")
        analyses, _, manifest = decided.run()
        self.assertEqual({r["analysis_id"]: r for r in manifest}["GCST90000002"]["stored_effect_scale"], "log_hazard")
        self.assertEqual({k: analyses["GCST90000002"][k] for k in SCALE_COLUMNS},
                         _rescaled(held["GCST90000002"], "log_hazard", ("120", "5880")))

    def test_an_sd_scale_no_tier_stores_is_refused(self) -> None:
        bare = self.fixture()
        document = yaml.safe_load(bare.fixture.config_path.read_text())
        del document["defaults"]["by_study_design"]["quantitative"]
        bare.fixture.config_path.write_text(yaml.safe_dump(document))
        bare.decide("GCST90000004\tsd\t\t\t\tPMID\tr\n")
        with self.assertRaisesRegex(CandidateError, "GCST90000004.*no distinct method tier"):
            load_candidate_configuration(bare.fixture.config_path, REPO_ROOT)

    def test_counts_from_both_reviewed_tables_are_refused(self) -> None:
        both = self.fixture()
        both.policy("sample_size_column_exclusions", "analysis_id\treason\n", "GCST90000004\tn is cases\n")
        both.policy("case_count_overrides", "analysis_id\tn_cases\treason\n", "GCST90000004\t555\tn is cases\n")
        both.decide("GCST90000004\tlog_or\t\t300\t5700\tPMID 1\tcounts estimated\n")
        with self.assertRaisesRegex(CandidateError, "both give its case count"):
            load_candidate_configuration(both.fixture.config_path, REPO_ROOT)

    def test_a_panel_source_with_no_publication_ancestry_is_refused(self) -> None:
        panel = self.fixture(panel=("GCST90000001",), no_ancestry=("GCST90000001",))
        with self.assertRaisesRegex(CandidateError, r"GCST90000001.*LD panel's.*source_superpopulation"):
            panel.derived()

    def test_a_panel_record_that_names_other_bytes_is_refused(self) -> None:
        panel = self.fixture(panel=("GCST90000001",))
        record = panel.fixture.root / "mirror" / "GCST90000001.frequency.json"
        record.write_text(json.dumps({**json.loads(record.read_text()), "output_sha256": "b" * 64}))
        with self.assertRaisesRegex(CandidateError, r"GCST90000001.*names other bytes"):
            panel.derived()

    # -- no table, no panel: nothing changes -------------------------------------------------

    def test_with_no_table_and_no_panel_source_the_manifest_and_contract_are_unchanged(self) -> None:
        plain = self.fixture()
        analyses, header, _ = plain.run()
        self.assertEqual(header, list(RESOLVER_MANIFEST_COLUMNS))
        self.assertNotIn("eaf_source", next(iter(analyses.values())))
        contract = json.loads((plain.fixture.work_root / STORE_ID / "resolver" / "resolution_receipt.json")
                              .read_text())["contract"]
        self.assertFalse({"effect_scale_decisions", "hits_decisions"} & set(contract))
        self.assertFalse((plain.fixture.registry_root / STORE_ID / amendment.SOURCE_REPAIRS_SIDECAR).exists())


class BundleSourceRepairsTests(unittest.TestCase):
    """The record a bundle or Increment carries: its own Analyses, by the Store's ids (#643)."""

    def test_it_keeps_the_emitted_analyses_under_their_store_ids(self) -> None:
        from manifest_generation.candidate_workflow import SOURCE_REPAIRS_COLUMNS, bundle_source_repairs
        head = "\t".join(SOURCE_REPAIRS_COLUMNS) + "\n"
        evidence = {"source_repairs.tsv": head + "S1\tlinear_0_1\tf\t" + "a" * 64 + "\t" + "b" * 64 + "\n"
                    + "S2\tse_from_p\tf\t" + "c" * 64 + "\t" + "d" * 64 + "\n"}
        analyses = "analysis_index\tanalysis_id\tsource_analysis_id\n0\tOGS-A\tS1\n1\tOGS-B\tS3\n"
        self.assertEqual(bundle_source_repairs(evidence, analyses),
                         {"source_repairs.tsv": head + "OGS-A\tlinear_0_1\tf\t" + "a" * 64 + "\t" + "b" * 64 + "\n"})
        self.assertEqual(bundle_source_repairs(evidence, analyses.replace("S1", "S4")), {})
        self.assertEqual(bundle_source_repairs({}, analyses), {})


class CommittedTablesTests(unittest.TestCase):
    """OGS-00011's tables are the owner's review, and a rebuild under them is what the rescale gave."""

    ROOT = "resources/generators/gwas-catalog-eur-hybrid/"

    def test_magic_keeps_its_own_beta_and_se_on_a_floor_that_only_rises(self) -> None:
        """The owner's decision of 27 December 2026 (#643): MAGIC takes no repair. GCST90002232 and 244 are
        rebuilt from their published file on a 1% floor; 227 and 238 stay as published, already on the study's
        own beta and SE at stricter 4% and 2.5% floors, with no decision and no hits row. OGS-00032's
        GCST90002237 and 243 are in no table."""
        from manifest_generation.p_value_tests import (
            read_effect_scale_decisions, read_hits_decisions, read_maf_threshold_overrides,
        )

        magic = ("GCST90002227", "GCST90002232", "GCST90002238", "GCST90002244")
        root = REPO_ROOT / self.ROOT
        decisions = read_effect_scale_decisions(root / "effect-scale-decisions.tsv")
        self.assertEqual({a: (decisions[a].scale, decisions[a].repair) for a in magic if a in decisions},
                         {"GCST90002232": ("sd", ""), "GCST90002244": ("sd", "")})
        self.assertEqual([a for a in magic if a in read_hits_decisions(root / "hits-decisions.tsv")], [])
        floors = read_maf_threshold_overrides(root / "maf-threshold-overrides.tsv")
        published = {r["analysis_id"]: r for r in _read_tsv(REPO_ROOT / "stores/OGS-00011/analyses.tsv")}
        self.assertEqual({a: floors[a].value for a in magic},
                         {"GCST90002227": "0.04", "GCST90002232": "0.01", "GCST90002238": "0.025",
                          "GCST90002244": "0.01"})
        for analysis_id in magic:
            self.assertGreaterEqual(float(floors[analysis_id].value), 0.01)
            self.assertGreaterEqual(float(floors[analysis_id].value), float(published[analysis_id]["maf_threshold"]))
        review = {r["analysis_id"]: r["owner_decision"].split(" ")[0]
                  for r in _read_tsv(root / "effect-scale-review" / "published.tsv")}
        self.assertEqual({a: review[a] for a in magic},
                         {"GCST90002227": "keep:published", "GCST90002232": "rebuild:original",
                          "GCST90002238": "keep:published", "GCST90002244": "rebuild:original"})
        for table in ("effect-scale-decisions.tsv", "hits-decisions.tsv", "maf-threshold-overrides.tsv",
                      "reviewed-exclusions.tsv"):
            text = (root / table).read_text(encoding="utf-8")
            self.assertNotIn("GCST90002237", text)
            self.assertNotIn("GCST90002243", text)

    def _candidates(self) -> set[str]:
        """The splice candidates decided in the scale table, which no published count includes."""
        return {r["analysis_id"] for r in _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/splice-candidates.tsv")}

    def test_every_splice_candidate_on_a_log_scale_has_case_and_control_counts(self) -> None:
        """Its row's, or the bundle's where its row gives none: a study with neither is left out as
        ``missing_case_control_counts`` only once the whole Increment is rendered (#647)."""
        bundle = {r["analysis_id"]: r for r in _read_tsv(REPO_ROOT / "stores/OGS-00011/analyses.tsv")}
        lacking = [
            row["analysis_id"]
            for row in _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/splice-candidates.tsv")
            if row["scale"].startswith("log_") and not any(
                all((counts.get(column) or "0") not in ("0", "0.0") for column in ("n_cases", "n_controls"))
                for counts in (row, bundle.get(row["analysis_id"], {}))
            )
        ]
        self.assertEqual(lacking, [])

    def test_the_splice_candidates_rows_name_the_files_they_were_read_from(self) -> None:
        """#640, #647 step 2: 585 GWAS Catalog candidates are screened, the 573 of them on panel frequencies
        have a direction row, and both tables name the same bytes: the
        repaired copy where there is one, else the filled file."""
        from manifest_generation.p_value_tests import (
            read_direction_checks,
            read_sample_size_confirmations,
            read_sample_size_overrides,
            read_scale_screen,
        )

        checks = read_direction_checks(REPO_ROOT / self.ROOT / "direction-checks.tsv")
        screen = read_scale_screen(REPO_ROOT / self.ROOT / "effect-scale-screen.tsv")
        left_out = {"GCST90267357", "GCST90565360"}
        self.assertEqual((len(screen), len(checks)), (585, 575))
        self.assertEqual(set(checks) - set(screen), left_out)
        for analysis_id in set(checks) - left_out:
            self.assertEqual(checks[analysis_id].source_sha256, screen[analysis_id].checksum, analysis_id)
        self.assertEqual({a for a, c in checks.items() if c.outcome == "failed"}, left_out)
        # Every sample size the screen flags is settled: the total corrected, n set aside, or both confirmed (#647).
        overrides = read_sample_size_overrides(REPO_ROOT / self.ROOT / "sample-size-overrides.tsv")
        set_aside = {r["analysis_id"] for r in _read_tsv(REPO_ROOT / self.ROOT / "sample-size-column-exclusions.tsv")}
        confirmed = read_sample_size_confirmations(REPO_ROOT / self.ROOT / "sample-size-confirmations.tsv")
        self.assertEqual({s.n_status for s in screen.values()}, {"pass", "flag", "untested"})
        flagged = {a for a, s in screen.items() if s.n_status == "flag"}
        self.assertEqual(flagged - set(overrides) - set_aside, set(confirmed))
        self.assertEqual({a: c.source_sha256 for a, c in confirmed.items()},
                         {a: screen[a].checksum for a in confirmed})
        # Every candidate passes the screen on its declared scale, or the owner decided it.
        candidates = self._candidates()
        self.assertEqual({a for a, s in screen.items() if s.measured_status != "pass"} - candidates, set())
        decided = read_effect_scale_decisions(REPO_ROOT / self.ROOT / "effect-scale-decisions.tsv")
        self.assertLessEqual(candidates, set(decided) & set(screen))
        raw = Path("/data/opengwasdb/raw/gwas-ssf")
        if not raw.is_dir():
            self.skipTest("the repaired and filled copies are not on this host")
        for analysis_id, row in screen.items():
            repaired = raw / f"repaired/{analysis_id}.repair.json"
            filled = raw / f"panel-frequency/ebi/{analysis_id}.frequency.json"
            self.assertEqual(repaired.exists(), bool(analysis_id in decided and decided[analysis_id].repair), analysis_id)
            if repaired.exists():
                record = json.loads(repaired.read_text(encoding="utf-8"))
                self.assertEqual(record["repair"], decided[analysis_id].repair, analysis_id)
            else:
                record = json.loads(filled.read_text(encoding="utf-8"))
            self.assertEqual(row.checksum, record["output_sha256"], analysis_id)

    def test_a_splice_candidate_cannot_also_be_decided_as_a_published_analysis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp)
            (probe / "stores/OGS-00011").mkdir(parents=True)
            shutil.copy(REPO_ROOT / "stores/OGS-00011/analyses.tsv", probe / "stores/OGS-00011/analyses.tsv")
            shutil.copytree(REPO_ROOT / self.ROOT, probe / self.ROOT)
            path = probe / self.ROOT / "effect-scale-review/splice-candidates.tsv"
            text = path.read_text(encoding="utf-8")
            for row, message in (
                ("GCST90029005\tlog_or\t\t\t\tx\ty\n", "decided as a published Analysis"),
                (text.splitlines()[1] + "\n", "named twice"),
                ("GCST000998\tsd\t\t\t\tx\ty\n", "a splice candidate for sd, and built on log_or"),
            ):
                with self.subTest(message=message):
                    path.write_text(text + row, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, message):
                        derive_effect_scale_decisions.derive(probe)

    def test_the_committed_tables_are_derived_from_the_review(self) -> None:
        self.assertEqual(derive_effect_scale_decisions.main(["--repo-root", str(REPO_ROOT), "--check"]), 0)

    def test_every_rescaled_analysis_is_decided_as_the_rescale_corrected_it(self) -> None:
        decided = read_effect_scale_decisions(REPO_ROOT / self.ROOT / "effect-scale-decisions.tsv")
        published = {r["analysis_id"]: r for r in _read_tsv(REPO_ROOT / "stores/OGS-00011/analyses.tsv")}
        rescaled = _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/rescale-ogs-00011.tsv")
        self.assertEqual(len(rescaled), 224)
        excluded = read_reviewed_exclusions(REPO_ROOT / self.ROOT / "reviewed-exclusions.tsv")
        # Removed after they were approved for the rescale: four whose directions cannot be recovered,
        # and four that hold only significant variants.
        self.assertEqual({r["analysis_id"] for r in rescaled} & set(excluded),
                         {"GCST90267408", "GCST90267409", "GCST90267410", "GCST90267411",
                          "GCST90444391", "GCST90444392", "GCST90444393", "GCST90444394"})
        for row in rescaled:
            if row["analysis_id"] in excluded:
                continue
            decision = decided[row["analysis_id"]]
            held = published[row["analysis_id"]]
            self.assertEqual(decision.scale, row["stored_effect_scale"])
            self.assertEqual(decision.repair, {"undo_sd": "", "linear_0_1": "linear_0_1"}[row["basis"]])
            self.assertEqual((decision.n_cases, decision.n_controls),
                             (row["n_cases"] or held["n_cases"], row["n_controls"] or held["n_controls"]))
        # GCST90029005: the rescale multiplied its stored SE by 1/(k(1-k)) = 4.279; a rebuild takes
        # that factor from its repaired copy, never from the original.
        self.assertEqual(decided["GCST90029005"].repair, "linear_0_1")

    def test_the_full_release_config_names_both_tables_and_loads_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = FixtureBuilder(Path(tmp)).build()
            document = yaml.safe_load(fixture.config_path.read_text())
            for key, name in (("effect_scale_decisions", "effect-scale-decisions.tsv"),
                              ("hits_decisions", "hits-decisions.tsv"),
                              ("reviewed_exclusions", "reviewed-exclusions.tsv")):
                document["release_policy"][key] = self.ROOT + name
            fixture.config_path.write_text(yaml.safe_dump(document))
            config = load_candidate_configuration(fixture.config_path, REPO_ROOT)
        self.assertEqual(len(set(config.effect_scale_decisions) - self._candidates()), 317)
        self.assertEqual(len(config.effect_scale_decisions), 429)
        self.assertEqual(len(config.hits_decisions), 39)
        self.assertEqual(len(config.reviewed_exclusions), 87)
        release = yaml.safe_load((REPO_ROOT / self.ROOT / "release-eur-hybrid-full.yaml").read_text())
        self.assertEqual(release["release_policy"]["effect_scale_decisions"], self.ROOT + "effect-scale-decisions.tsv")
        self.assertEqual(release["release_policy"]["hits_decisions"], self.ROOT + "hits-decisions.tsv")
        self.assertEqual(release["release_policy"]["reviewed_exclusions"], self.ROOT + "reviewed-exclusions.tsv")

    def test_the_owners_removals_are_all_excluded_and_decided_nowhere_else(self) -> None:
        """The 22 removals of the paper review, the 2 of the genotype-SD review, the 33 included
        joint tests and the 30 with wrong or no directions, another study's data or only significant
        variants (#643)."""
        excluded = read_reviewed_exclusions(REPO_ROOT / self.ROOT / "reviewed-exclusions.tsv")
        review = (_read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/published.tsv")
                  + [r for r in _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/genotype-sd.tsv")
                     if r["set"] == "published"])
        removals = {r["analysis_id"] for r in review if r["owner_decision"].split(" ")[0] in
                    ("remove", "remove_until_settled")}
        # The owner's 33, frozen as reviewed on 27 December: each declared a joint test, and the two
        # other joint tests already excluded then (no build-eligible rows) (#643).
        frozen = _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/joint-tests.tsv")
        joint = {r["analysis_id"] for r in frozen}
        declared = {r["analysis_id"] for r in _read_tsv(REPO_ROOT / self.ROOT / "p-value-tests.tsv")
                    if r["p_value_test"] == "joint_2df"}
        self.assertEqual({(r["owner_decision"], r["decided"]) for r in frozen}, {("remove", "2026-12-27")})
        self.assertEqual(declared - joint, {"GCST90016585", "GCST90016590"})
        self.assertEqual((len(removals), len(joint)), (24, 33))
        self.assertLessEqual({"GCST90292553", "GCST90841466"}, removals)
        directions = {r["analysis_id"] for r in _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/directions.tsv")
                      if r["owner_decision"] in ("remove", "remove_until_settled")}
        self.assertEqual(len(directions), 30)
        self.assertEqual(set(excluded), removals | joint | directions)
        self.assertIn("GCST90809398", excluded)  # the joint test the review saw readmitted
        decided = read_effect_scale_decisions(REPO_ROOT / self.ROOT / "effect-scale-decisions.tsv")
        hits = _read_tsv(REPO_ROOT / self.ROOT / "hits-decisions.tsv")
        self.assertFalse(set(excluded) & (set(decided) | {r["analysis_id"] for r in hits}))

    def test_every_analysis_of_the_sd_review_is_decided_once_with_its_reviewed_scale_and_counts(self) -> None:
        """The 187 the owner reviewed on 26 December: 184 rescaled, two rebuilt from source and one
        removed; the paper review's rebuilds (Wen's six) override the scale they were approved at (#643)."""
        decided = read_effect_scale_decisions(REPO_ROOT / self.ROOT / "effect-scale-decisions.tsv")
        excluded = read_reviewed_exclusions(REPO_ROOT / self.ROOT / "reviewed-exclusions.tsv")
        reviewed = _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/sd-labelled.tsv")
        rebuilt = {r["analysis_id"] for r in _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/published.tsv")
                   if r["owner_decision"].startswith("rebuild:")}
        self.assertEqual(len(reviewed), 187)
        for row in reviewed:
            if row["analysis_id"] in rebuilt or row["analysis_id"] in excluded:
                continue
            decision = decided[row["analysis_id"]]
            self.assertEqual((decision.scale, decision.n_cases, decision.n_controls),
                             (row["scale"], row["n_cases"], row["n_controls"]), row["analysis_id"])
        self.assertEqual({a: (decided[a].scale, decided[a].repair) for a in ("GCST90295971", "GCST90827693")},
                         {"GCST90295971": ("log_hazard", ""), "GCST90827693": ("log_hazard", "")})
        self.assertIn("GCST90292553", excluded)

    def test_the_reversed_analyses_are_rebuilt_on_their_published_scale(self) -> None:
        """A reversal changes the sign alone, so the scale stays the published row's (#643)."""
        decided = read_effect_scale_decisions(REPO_ROOT / self.ROOT / "effect-scale-decisions.tsv")
        published = {r["analysis_id"]: r for r in _read_tsv(REPO_ROOT / "stores/OGS-00011/analyses.tsv")}
        reversed_ = {a: d for a, d in decided.items() if d.repair in REVERSALS and a not in self._candidates()}
        self.assertEqual(len(reversed_), 19)
        for analysis_id, decision in reversed_.items():
            self.assertEqual(decision.scale, published[analysis_id]["stored_effect_scale"], analysis_id)
            self.assertEqual((decision.n_cases, decision.n_controls), ("", ""))

    def test_the_counted_repairs_are_one_list(self) -> None:
        """The copies' contract names them; the repair tool and the decisions' log-odds rule read it."""
        from manifest_generation import p_value_tests, source_repair

        self.assertEqual(source_repair.COUNTED, tuple(bundle.COUNTED_REPAIRS))
        self.assertEqual(p_value_tests._LOG_ODDS_REPAIRS, frozenset(bundle.COUNTED_REPAIRS))
        self.assertLessEqual(set(bundle.COUNTED_REPAIRS), set(REPAIRS))

    def test_the_rounded_ses_are_rebuilt_from_p_on_their_published_scale(self) -> None:
        """The owner's decision on #643: the published beta with Z from P, SE = |beta| / z(P)."""
        decided = read_effect_scale_decisions(REPO_ROOT / self.ROOT / "effect-scale-decisions.tsv")
        published = {r["analysis_id"]: r for r in _read_tsv(REPO_ROOT / "stores/OGS-00011/analyses.tsv")}
        rounded = {a for a, d in decided.items()
                   if d.repair == "se_from_p" and "rounded" in d.reason and a not in self._candidates()}
        self.assertEqual(rounded, set(derive_effect_scale_decisions.ROUNDED_SE))
        self.assertEqual(len(rounded), 16)
        for analysis_id in rounded:
            self.assertEqual((decided[analysis_id].scale, decided[analysis_id].n_cases),
                             (published[analysis_id]["stored_effect_scale"], ""), analysis_id)

    def test_the_genotype_sd_review_is_decided_through_its_repairs_with_its_counts(self) -> None:
        """46 published become log odds through the two counted repairs; GCST90672046 stays on the
        SD scale through plain per_genotype_sd (#643, the owner's review of 27 December)."""
        decided = read_effect_scale_decisions(REPO_ROOT / self.ROOT / "effect-scale-decisions.tsv")
        review = [r for r in _read_tsv(REPO_ROOT / self.ROOT / "effect-scale-review/genotype-sd.tsv")
                  if r["set"] == "published" and r["owner_decision"].startswith("rebuild:")]
        self.assertEqual(len(review), 47)
        for row in review:
            repair = row["owner_decision"].removeprefix("rebuild:")
            decision = decided[row["analysis_id"]]
            if repair == "per_genotype_sd":
                self.assertEqual((row["analysis_id"], decision.scale, decision.repair), ("GCST90672046", "sd", repair))
                continue
            self.assertIn(repair, ("per_genotype_sd_standardised", "per_genotype_sd_lmor"))
            self.assertEqual((decision.scale, decision.repair, decision.n_cases, decision.n_controls),
                             ("log_or", repair, row["n_cases"], row["n_controls"]), row["analysis_id"])
        self.assertEqual(sum(d.repair == "per_genotype_sd_standardised" for d in decided.values()), 40)
        self.assertEqual(sum(d.repair == "per_genotype_sd_lmor" for d in decided.values()), 6)

    def test_the_tables_stand_when_the_splice_drops_replaces_and_rescales_published_rows(self) -> None:
        """Nothing the tables derive from moves with the rows this splice changes (#643): a real
        drop-only Increment of the 87 removals, folded, then the decided rows as the rescale and a
        replacement write them (the decided scale and counts, a new copy's checksum)."""
        from manifest_generation.emit import IncrementCandidate, emit_increment
        from ogstores import increment

        before = derive_effect_scale_decisions.cross_check(REPO_ROOT)
        decided = read_effect_scale_decisions(REPO_ROOT / self.ROOT / "effect-scale-decisions.tsv")
        excluded = read_reviewed_exclusions(REPO_ROOT / self.ROOT / "reviewed-exclusions.tsv")
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp)
            registry = probe / "stores"
            # The published bundle only: the splice's own Increment stays open until it is published.
            shutil.copytree(REPO_ROOT / "stores/OGS-00011", registry / "OGS-00011",
                            ignore=shutil.ignore_patterns("increments"))
            (probe / derive_effect_scale_decisions.GENERATOR).parent.mkdir(parents=True)
            (probe / derive_effect_scale_decisions.GENERATOR).symlink_to(
                REPO_ROOT / derive_effect_scale_decisions.GENERATOR, target_is_directory=True)
            candidate = IncrementCandidate(
                store_id="OGS-00011", reason="#643: the owner's removals", commands=("drop-only probe",),
                drops=tuple({"analysis_id": a, "reason": "#643 owner's removal", "defect": True} for a in sorted(excluded)),
                erratum={"issue": "https://github.com/opengwas/opengwasdb-stores/issues/643", "text": "removals"})
            loaded = bundle.load("OGS-00011", registry_root=registry)
            folded = increment.fold(loaded, int(emit_increment(candidate, registry).name))
            rows = list(csv.DictReader(io.StringIO(folded["analyses.tsv"]), delimiter="\t"))
            self.assertEqual({r["analysis_id"] for r in rows if r["analysis_id"] in excluded
                              and r["exclude_from_build"] == "true"}, set(excluded))
            for row in rows:
                decision = decided.get(row["analysis_id"])
                if decision is not None:
                    row.update(stored_effect_scale=decision.scale, checksum=hashlib.sha256(row["checksum"].encode()).hexdigest())
                    if decision.n_cases:
                        row.update(n_cases=decision.n_cases, n_controls=decision.n_controls)
            with (registry / "OGS-00011/analyses.tsv").open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(rows[0]), delimiter="\t", lineterminator="\n",
                                        quoting=csv.QUOTE_NONE, quotechar=None, escapechar="\\")
                writer.writeheader()
                writer.writerows(rows)
            self.assertEqual(derive_effect_scale_decisions.main(["--repo-root", str(probe), "--check"]), 0)
            self.assertEqual(derive_effect_scale_decisions.cross_check(probe), before)

    def test_every_decided_published_analysis_is_in_exactly_one_table(self) -> None:
        """Both ways (#643): each published Analysis the issue or effect-scale-review decides is in
        exactly one of the scale and exclusion tables (a kept one in neither), a hits decision only
        where the decision kept a disagreement; and every row of those tables has such a decision."""
        totals = derive_effect_scale_decisions.cross_check(REPO_ROOT)
        self.assertEqual(totals["tables"], {"effect_scale_decisions": 429, "hits_decisions": 39,
                                            "reviewed_exclusions": 87})
        self.assertEqual(sum(totals["decisions"].values()), totals["decided"])


class ScreenReadsTheSameTableTests(unittest.TestCase):
    """The screen's ``--decisions`` is the release's table, so the two cannot disagree."""

    def _screened(self, row: dict[str, str]) -> effect_scale_screen.Screened:
        held = effect_scale_screen.Screened(**{
            **{f.name: "" for f in fields(effect_scale_screen.Screened)},
            "analysis_id": "A", "status": "hold", "scale_status": "hold", "hits_status": "pass",
        })
        return effect_scale_screen.apply_decision(held, row)

    def test_a_release_decision_row_is_a_screen_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "decisions.tsv"
            path.write_text(
                DECISIONS_HEADER
                + "U\tlog_or\t\t300\t5700\tPMID 1\tlogistic\n"
                + "L\tlog_or\tlinear_0_1\t92068\t155263\tPMID 2\tBOLT-LMM on 0/1\n"
                + "G\tsd\tper_genotype_sd\t\t\tPMID 3\tper SD of genotype\n"
                + "N\tlog_or\tneff_z_to_log_or\t100\t900\tPMID 4\tz over sqrt(2pq Neff)\n"
                + "S\tlog_or\tper_genotype_sd_standardised\t29475\t63482\tPMID 5\tdoubly standardised\n"
                + "C\tlog_or\tper_genotype_sd_lmor\t29475\t63482\tPMID 6\tLMOR of a standardised effect\n"
                + "Z\tsd\tz_to_beta\t\t\tPMID 7\tZ-score meta-analysis\n"
                + "O\tlog_or\tor_to_log_or\t\t\tPMID 8\todds ratio written as beta\n",
                encoding="utf-8")
            release = read_effect_scale_decisions(path)
            screen = {row["analysis_id"]: row for row in effect_scale_screen.read_table(
                path, ("analysis_id", "scale", "source", "reason"))}
        self.assertEqual(set(release), set(screen))
        verdicts = {a: self._screened(row) for a, row in screen.items()}
        self.assertEqual((verdicts["U"].status, verdicts["U"].likely_scale, verdicts["U"].multiply_by),
                         ("pass", "log_or", ""))
        self.assertEqual((verdicts["L"].status, verdicts["L"].likely_scale), ("convert", "linear_0_1"))
        self.assertAlmostEqual(float(verdicts["L"].multiply_by), 4.279, places=3)  # GCST90029005's factor
        self.assertEqual((verdicts["G"].status, verdicts["G"].multiply_by),
                         ("convert", effect_scale_screen.PER_VARIANT))
        self.assertEqual((verdicts["N"].status, verdicts["N"].multiply_by), ("convert", "2"))
        # k = 29475/92957: 1/sqrt(k(1-k)) = 2.14897 and sqrt(k(1-k)) = 0.46534, each beside 1/sqrt(2p(1-p)).
        self.assertEqual((verdicts["S"].status, verdicts["S"].likely_scale, verdicts["S"].multiply_by),
                         ("convert", "per_genotype_sd", "2.14897/sqrt(2p(1-p))"))
        self.assertEqual((verdicts["C"].status, verdicts["C"].multiply_by), ("convert", "0.46534/sqrt(2p(1-p))"))
        # Formulas, not factors: the screen says what the repair writes.
        self.assertEqual((verdicts["Z"].status, verdicts["Z"].likely_scale, verdicts["Z"].multiply_by),
                         ("convert", "z_score", "z/sqrt(2p(1-p)(n+z^2))"))
        self.assertEqual((verdicts["O"].status, verdicts["O"].likely_scale, verdicts["O"].multiply_by),
                         ("convert", "odds_ratio", "sign(beta) ln|beta|"))


if __name__ == "__main__":
    unittest.main()
