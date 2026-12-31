"""The 0.4.0 attestation uses recorded CPRA identity and explicit owner pins."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from ogstores import increment, paths
from test_increments import AttestationTestCase, STORE_ID, accept

GENOME = "/fixture/byte-genome"
DBSNP = "/fixture/derived-dbSNP"
LD = "/fixture/ld"
VARIANTS = "/fixture/variants.tsv.gz"

SHA = "a" * 64
SEQUENCE = {"assembly": "GRCh38", "digest": SHA}
FORM = {"alleles": "ref_alt", "signed_for": "alt", "indels": "left_aligned", "sequence": SEQUENCE}
TABLE = {"format": "opengwasdb-dbsnp-rsids", "format_version": 2, "sequence_digest": SHA}
FINGERPRINT = {"algorithm": "opengwasdb-release-fingerprint-v1", "sha256": "b" * 64, "n_files": 83}
DBSNP_PINS = {
    f"dbsnp/{name}": SHA for name in (
        "provenance.json", "snv_key.npy", "snv_rsid.npy", "other_site.npy",
        "other_alleles_utf8.npy", "other_alleles_offsets.npy", "other_rsid.npy",
        "merged_rsid.npy", "merged_current_rsid.npy", "disputes.tsv.gz",
    )
}


def dense_attestation(release_id: str = "parent", fingerprint: dict | None = None) -> dict:
    """What a Dense Store's `source-record.json` states: no source assembly, Variant Reference or panel."""
    record = {
        "format_version": "0.4.0", "store_id": STORE_ID, "release_id": release_id,
        "source_fingerprint": fingerprint or FINGERPRINT, "cpra_normal_form": FORM,
        "dbsnp": {"build": "157", "reference": "GRCh38.p14", "table": TABLE,
                  "vcf_sha256": "c" * 64, "merged_sha256": "d" * 64},
        "dbsnp_inputs": DBSNP_PINS, "ld_panel_digest": SHA, "indexed_subsets": {},
    }
    return {**record, "attested_by": "Owner Name", "evidence": dict.fromkeys(record, "fixture receipt")}


class TestCpraSourceRecord(AttestationTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_record("build", [
            "opengwasdb", "build-hybrid", "work/analyses.tsv", "store.partial",
            "--variant-reference", VARIANTS, "--byte-genome", GENOME, "--dbsnp", DBSNP,
            "--source-assembly", "hg38",
        ])
        self.write_record("complete", [
            "opengwasdb", "complete-hybrid", "observed", "store.partial",
            "--byte-genome", GENOME, "--dbsnp", DBSNP, "--ld-panel", LD, "--ancestry", "EUR",
        ])
        self.validation = yaml.safe_load((self.root / "validation.yaml").read_text())
        self.validation["observed"].update({"format_version": "0.4.0", "release_id": "completed"})
        self.write_validation()
        self.info = {
            "store_id": STORE_ID, "release_id": "completed", "format_version": "0.4.0",
            "primary_layout": "hybrid", "completion_state": "reference_completed",
            "reference_assembly": "GRCh38", "cpra_normal_form": FORM,
            "fingerprint": FINGERPRINT,
            "provenance": {
                "reference_sequence": {**SEQUENCE, "path": GENOME, "sha256": "e" * 64},
                "variant_reference": VARIANTS,
                "dbsnp": {"build": "157", "reference": "GRCh38.p14", "table": TABLE,
                          "vcf": {"sha256": "c" * 64}, "merged": {"sha256": "d" * 64},
                          "aliases": 2, "variants": {"named": 4}},
                "completion": {"ld_panel_digest": SHA, "ld_panel_path": LD, "ancestry": "EUR"},
            },
        }

    def write_validation(self) -> None:
        (self.root / "validation.yaml").write_text(yaml.safe_dump(self.validation))

    @property
    def increment_path(self) -> Path:
        return self.root / "increments" / "0001"

    def cpra_args(self, *, evidence: bool = True, pins: dict[str, str] | None = None) -> list[str]:
        args = ["--attested-by", "Fixture Owner", "--variant-reference-sha256", SHA]
        if evidence:
            args.extend(("--reference-evidence", "frozen build receipt for CPRA fixture"))
        for name, digest in (DBSNP_PINS if pins is None else pins).items():
            args.extend(("--dbsnp-input-sha256", f"{name}={digest}"))
        return args

    def invoke(self, args: list[str]) -> tuple[int, str]:
        with patch("ogstores.source_record.run_engine_json", return_value=self.info, create=True) as read:
            result = self.run_writer(*args)
        if result[0] == 0:
            read.assert_called_once_with([
                "opengwasdb", "info", str(paths.store_path(STORE_ID, root=self.artifacts)),
                "--format", "json", "--fingerprint",
            ])
        return result

    def test_assemble_and_accept_cpra_source_record(self) -> None:
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 0, error)
        recorded = self.written()
        self.assertEqual(recorded["format_version"], "0.4.0")
        self.assertEqual(recorded["source_fingerprint"], FINGERPRINT)
        self.assertEqual(recorded["cpra_normal_form"], FORM)
        self.assertEqual(recorded["source_assembly"], "GRCh38")
        self.assertEqual(recorded["dbsnp_inputs"], DBSNP_PINS)
        self.assertEqual(recorded["dbsnp"], {
            "build": "157", "reference": "GRCh38.p14", "table": TABLE,
            "vcf_sha256": "c" * 64, "merged_sha256": "d" * 64,
        })
        self.assertNotIn("rsid_conflict_policy", recorded)
        self.assertIn("frozen build receipt", recorded["evidence"]["dbsnp_inputs"])
        self.assertEqual(recorded["indexed_subsets"]["hm3"]["overflow_only"], "skip")
        accept(self.increment_path)
        self.assertEqual(increment.check(self.load()), [])
        record_path = self.increment_path / increment.SOURCE_RECORD_FILE
        recorded["dbsnp_inputs"]["dbsnp/snv_rsid.npy"] = "f" * 64
        record_path.write_text(json.dumps(recorded))
        self.assertTrue(any("changed after the owner accepted" in err for err in increment.check(self.load())))

    def test_a_version_1_dbsnp_table_is_not_recorded(self) -> None:
        """The engine reads only table version 2 (opengwasdb#541: version 1 withheld a
        disputed CPRA), so a record naming version 1 names a table it would refuse."""
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 0, error)
        recorded = self.written()
        accept(self.increment_path)
        recorded["dbsnp"]["table"]["format_version"] = 1
        (self.increment_path / increment.SOURCE_RECORD_FILE).write_text(json.dumps(recorded))
        self.assertTrue(any("'dbsnp'" in err for err in increment.check(self.load())))

    def test_refuse_missing_or_ambiguous_attested_physical_pins(self) -> None:
        cases = (
            (self.cpra_args(evidence=False), "--reference-evidence"),
            (self.cpra_args(pins={k: v for k, v in DBSNP_PINS.items() if k != "dbsnp/snv_rsid.npy"}),
             "dbsnp/snv_rsid.npy"),
            ([*self.cpra_args(), "--dbsnp-input-sha256", f"dbsnp/snv_rsid.npy={SHA}"], "twice"),
            ([*self.cpra_args(), "--ld-panel-digest", "f" * 64], "LD panel digest disagrees"),
        )
        for args, expected in cases:
            with self.subTest(expected=expected):
                code, error = self.invoke(args)
                self.assertEqual(code, 1)
                self.assertIn(expected, error)
                self.assertFalse((self.increment_path / increment.SOURCE_RECORD_FILE).exists())

    def test_refuse_stale_identity_and_non_alt_normal_form(self) -> None:
        for key, value, expected in (
            ("release_id", "different", "release identity"),
            ("format_version", "0.3.1", "0.4.0"),
            ("cpra_normal_form", {**FORM, "signed_for": "a1"}, "cpra_normal_form"),
            ("fingerprint", {**FINGERPRINT, "sha256": "short"}, "source_fingerprint"),
        ):
            with self.subTest(key=key), patch.dict(self.info, {key: value}):
                code, error = self.invoke(self.cpra_args())
                self.assertEqual(code, 1)
                self.assertIn(expected, error)

    def test_refuse_changed_build_completion_reference_argv(self) -> None:
        record = paths.record_path(STORE_ID, "complete", root=self.artifacts)
        payload = json.loads(record.read_text())
        argv = [*payload["argv"], f"--dbsnp={DBSNP}"]
        self.write_record("complete", argv)
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 1)
        self.assertIn("--dbsnp", error)
        self.assertIn("twice", error)
        argv.pop()
        argv[argv.index("--dbsnp") + 1] = "/fixture/other-dbSNP"
        self.write_record("complete", argv)
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 1)
        self.assertIn("Build and Completion", error)

    def test_reject_legacy_downgrade_and_malformed_cpra_bundle(self) -> None:
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 0, error)
        good = self.written()
        record_path = self.increment_path / increment.SOURCE_RECORD_FILE
        cases = (
            ({key: value for key, value in good.items() if key != "format_version"}, "format_version"),
            ({**good, "rsid_conflict_policy": "refuse"}, "rsid_conflict_policy"),
            ({**good, "dbsnp": {**good["dbsnp"], "aliases": 1}}, "dbsnp"),
            ({**good, "dbsnp_inputs": {"dbsnp/../snv_key.npy": SHA}}, "dbsnp"),
        )
        for malformed, expected in cases:
            with self.subTest(expected=expected):
                record_path.write_text(json.dumps(malformed))
                accept(self.increment_path)
                errors = increment.check(self.load())
                self.assertTrue(any(expected in message for message in errors), errors)


    def test_refuse_disagreement_with_recorded_build_pins_and_lifted_source(self) -> None:
        with patch.dict(self.info["provenance"], {"build_inputs": {"variant_reference_sha256": "f" * 64}}):
            code, error = self.invoke(self.cpra_args())
            self.assertEqual(code, 1)
            self.assertIn("disagrees with the published Build provenance", error)

        record = paths.record_path(STORE_ID, "build", root=self.artifacts)
        argv = json.loads(record.read_text())["argv"]
        argv[argv.index("--source-assembly") + 1] = "hg19"
        self.write_record("build", argv)
        materialised = paths.build_manifest_path(STORE_ID, root=self.artifacts)
        materialised.write_text(materialised.read_text().replace("GRCh38", "GRCh37"))
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 1)
        self.assertIn("effective source assembly GRCh37 differs", error)

    def test_reject_linked_destination_and_duplicate_cpra_json_key(self) -> None:
        target = self.increment_path / increment.SOURCE_RECORD_FILE
        external = Path(self._tmp.name) / "external-record.json"
        external.write_text("unchanged")
        target.symlink_to(external)
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 1)
        self.assertIn("symbolic link", error)
        self.assertEqual(external.read_text(), "unchanged")
        self.assertTrue(target.is_symlink())
        target.unlink()

        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 0, error)
        target.write_text(target.read_text().replace("{", '{"format_version": "0.4.0", ', 1))
        accept(self.increment_path)
        errors = increment.check(self.load())
        self.assertTrue(any("duplicate JSON key 'format_version'" in message for message in errors), errors)


class TestCorrectedSourceRecord(TestCpraSourceRecord):
    """A Store corrected in place keeps no complete.json or completion-indexed-subset record (#647, #619).

    The attestation is derived from what the correction leaves: its completion register record,
    which names the accepted correction and the archive of the release it replaced, and the
    published Store's own provenance, bound to the correction by its candidate fingerprint.
    """

    def setUp(self) -> None:
        super().setUp()
        records = paths.records_dir(STORE_ID, root=self.artifacts)
        for step in ("complete", "completion-indexed-subset-hm3"):
            (records / f"{step}.json").unlink()
        self.archive = paths.replaced_dir(STORE_ID, "20261225T092654Z", root=self.artifacts)
        (self.archive / "records").mkdir(parents=True)
        self.correction = {"producer": "correction", "candidate": {"release_id": "completed",
                                                                   "fingerprint": FINGERPRINT}}
        self.write_correction(post_steps=["completion-clump", "completion-indexed-subset-hm3"])
        self.write_archived("completion-validate", [
            "opengwasdb", "validate", "store.partial", "--byte-genome", GENOME, "--dbsnp", DBSNP])
        self.subset_input = "a" * 64  # build.yaml's checksum of the hm3 variant list

    def write_correction(self, post_steps: list[str]) -> None:
        records = paths.records_dir(STORE_ID, root=self.artifacts)
        (records / "correction.json").write_text(json.dumps({
            "step": "correction", "store_id": STORE_ID, "success": True, "argv": ["publish-correction"],
            "correction": self.correction, "post_steps": post_steps}))
        (records / "completion-register.json").write_text(json.dumps({
            "step": "completion-register", "store_id": STORE_ID, "success": True, "argv": [],
            "inputs": [str(records / "correction.json")], "correction": self.correction,
            "replaced_archive": str(self.archive)}))

    def write_archived(self, step: str, argv: list[str]) -> None:
        (self.archive / "records" / f"{step}.json").write_text(json.dumps({
            "step": step, "store_id": STORE_ID, "argv": argv, "success": True}))

    def invoke(self, args: list[str]) -> tuple[int, str]:
        self.write_subset()
        return super().invoke(args)

    def write_subset(self) -> None:
        # The published subset's own recorded attributes, as the engine writes them.
        group = paths.store_path(STORE_ID, root=self.artifacts) / "dense" / "data.zarr" / "indexed_subsets" / "hm3"
        group.mkdir(parents=True, exist_ok=True)
        attributes = {} if self.subset_input is None else {"input_sha256": self.subset_input}
        (group / "zarr.json").write_text(json.dumps({"zarr_format": 3, "node_type": "group",
                                                     "attributes": attributes}))

    def test_assemble_and_accept_cpra_source_record(self) -> None:
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 0, error)
        recorded = self.written()
        self.assertEqual(recorded["ld_panel_digest"], SHA)
        self.assertEqual(recorded["indexed_subsets"], {"hm3": {"variant_list_path": "/data/hm3.txt",
                                                               "overflow_only": "skip"}})
        evidence = recorded["evidence"]
        self.assertIn("no complete.json", evidence["ld_panel_digest"])
        self.assertIn("candidate fingerprint", evidence["ld_panel_digest"])
        self.assertIn(str(self.archive / "records" / "completion-validate.json"), evidence["dbsnp_inputs"])
        self.assertIn("build.yaml", evidence["indexed_subsets"]["hm3"])
        self.assertIn("overflow-only", evidence["indexed_subsets"]["hm3"])
        accept(self.increment_path)
        self.assertEqual(increment.check(self.load()), [])

    def test_a_completion_record_the_archived_release_keeps_is_read(self) -> None:
        self.write_archived("complete", [
            "opengwasdb", "complete-hybrid", "observed", "store.partial",
            "--byte-genome", GENOME, "--dbsnp", DBSNP, "--ld-panel", LD, "--ancestry", "EUR"])
        self.write_archived("completion-indexed-subset-hm3", [
            "opengwasdb", "build-indexed-subset", "store", "--name", "hm3",
            "--variant-list", "/data/hm3.txt", "--overflow-only", "skip"])
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 0, error)
        evidence = self.written()["evidence"]
        self.assertIn(str(self.archive / "records" / "complete.json"), evidence["ld_panel_digest"])
        self.assertIn(str(self.archive / "records" / "completion-indexed-subset-hm3.json"),
                      evidence["indexed_subsets"]["hm3"])

        self.write_archived("complete", [
            "opengwasdb", "complete-hybrid", "observed", "store.partial",
            "--byte-genome", GENOME, "--dbsnp", "/fixture/other-dbSNP", "--ld-panel", LD, "--ancestry", "EUR"])
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 1)
        self.assertIn("Build and Completion", error)

    def test_what_the_correction_left_must_bind_the_published_store(self) -> None:
        def refused(expected: str) -> None:
            code, error = self.invoke(self.cpra_args())
            self.assertEqual(code, 1)
            self.assertIn(expected, error)
            self.assertFalse((self.increment_path / increment.SOURCE_RECORD_FILE).exists())

        self.subset_input = "f" * 64
        refused("hm3")
        self.subset_input = None
        refused("records no input_sha256")
        self.subset_input = "a" * 64
        self.write_correction(post_steps=["completion-clump"])
        refused("completion-indexed-subset-hm3")
        self.correction["candidate"] = {"release_id": "completed", "fingerprint": {**FINGERPRINT, "sha256": "c" * 64}}
        self.write_correction(post_steps=["completion-indexed-subset-hm3"])
        refused("fingerprint")

    def test_a_post_addition_after_the_correction_is_followed_to_its_candidate(self) -> None:
        """ADR 0044 adds files to the corrected Store, so its fingerprint is no longer the candidate's (#647 review).

        The correction's register record goes to the post-addition's archive with the Store it
        published. That Store must be the correction's candidate, by fingerprint; each addition
        since must have kept its release and its Completion provenance.
        """
        records = paths.records_dir(STORE_ID, root=self.artifacts)
        added = paths.replaced_dir(STORE_ID, "20261229T101500Z", root=self.artifacts)
        (added / "records").mkdir(parents=True)
        (added / "store.opengwasdb").mkdir()
        (added / "records" / "completion-register.json").write_text((records / "completion-register.json").read_text())
        # As ADR 0044 records it: the recount first, the added step, the overview regenerated last.
        addition = {"added_at": "2026-12-29T10:15:00Z", "release_id": "completed",
                    "steps": ["completion-recount-top-hits", "completion-rho", "completion-overview"],
                    "records": [str(records / "completion-rho.json")], "replaced_archive": str(added)}
        (records / "completion-register.json").write_text(json.dumps({
            "step": "completion-register", "store_id": STORE_ID, "success": True, "argv": [],
            "inputs": [str(records / "correction.json"), str(records / "completion-rho.json")],
            "correction": self.correction, "replaced_archive": str(added), "post_additions": [addition]}))
        live = {**self.info, "fingerprint": {**FINGERPRINT, "sha256": "9" * 64, "n_files": 90}}
        archived = dict(self.info)

        def run(expected: str | None = None) -> None:
            def info(argv: list[str]) -> dict:
                return archived if argv[2] == str(added / "store.opengwasdb") else live
            self.write_subset()
            with patch("ogstores.source_record.run_engine_json", side_effect=info, create=True):
                code, error = self.run_writer(*self.cpra_args())
            if expected is None:
                self.assertEqual(code, 0, error)
                self.assertIn("20261229T101500Z", self.written()["evidence"]["ld_panel_digest"])
                self.assertEqual(self.written()["source_fingerprint"], live["fingerprint"])
            else:
                self.assertEqual(code, 1)
                self.assertIn(expected, error)

        run()
        for change, expected in (
            ({"fingerprint": {**FINGERPRINT, "sha256": "c" * 64}}, "candidate fingerprint"),
            ({"release_id": "other"}, "release"),
            ({"provenance": {**self.info["provenance"], "completion": {
                "ld_panel_digest": "f" * 64, "ld_panel_path": LD, "ancestry": "EUR"}}}, "Completion provenance"),
        ):
            with self.subTest(change=list(change)):
                (self.increment_path / increment.SOURCE_RECORD_FILE).unlink(missing_ok=True)
                archived = {**self.info, **change}
                run(expected)
        archived = dict(self.info)
        for steps, expected in (
            (["completion-reindex"], "completion-reindex"),  # not a step ADR 0044 adds
            (["completion-overview", "completion-rho"], "order"),  # the overview is regenerated last
            (["completion-rho", "completion-recount-top-hits"], "order"),  # the recount comes first
            (["completion-recount-top-hits"], "nothing"),  # a recount alone adds nothing
            (["rho"], "completion phase"),  # a corrected Store's additions are its completion phase's
        ):
            with self.subTest(steps=steps):
                (self.increment_path / increment.SOURCE_RECORD_FILE).unlink(missing_ok=True)
                addition["steps"] = steps
                (records / "completion-register.json").write_text(json.dumps({
                    "step": "completion-register", "store_id": STORE_ID, "success": True, "argv": [],
                    "inputs": [str(records / "correction.json")], "correction": self.correction,
                    "replaced_archive": str(added), "post_additions": [addition]}))
                run(expected)
        addition["steps"] = ["completion-overview"]  # only the overview was missing: recounted, regenerated
        (records / "completion-register.json").write_text(json.dumps({
            "step": "completion-register", "store_id": STORE_ID, "success": True, "argv": [],
            "inputs": [str(records / "correction.json")], "correction": self.correction,
            "replaced_archive": str(added), "post_additions": [addition]}))
        (self.increment_path / increment.SOURCE_RECORD_FILE).unlink(missing_ok=True)
        run()

    def test_a_store_that_was_not_corrected_still_needs_its_completion_record(self) -> None:
        (paths.records_dir(STORE_ID, root=self.artifacts) / "completion-register.json").unlink()
        code, error = self.invoke(self.cpra_args())
        self.assertEqual(code, 1)
        self.assertIn("complete.json", error)

    # The parent's cases that rewrite complete.json do not describe a corrected Store.
    test_refuse_changed_build_completion_reference_argv = None

    def test_refuse_stale_identity_and_non_alt_normal_form(self) -> None:
        # Another fingerprint is refused sooner here: it is not the correction's candidate.
        for key, value, expected in (
            ("release_id", "different", "release identity"),
            ("format_version", "0.3.1", "0.4.0"),
            ("cpra_normal_form", {**FORM, "signed_for": "a1"}, "cpra_normal_form"),
            ("fingerprint", {**FINGERPRINT, "sha256": "short"}, "candidate fingerprint"),
        ):
            with self.subTest(key=key), patch.dict(self.info, {key: value}):
                code, error = self.invoke(self.cpra_args())
                self.assertEqual(code, 1)
                self.assertIn(expected, error)


class TestDenseSourceRecord(AttestationTestCase):
    """A Dense Store's attestation: the dbSNP files its build read, and no pin its fixed axis stands for (ADR 0125 §5)."""

    def setUp(self) -> None:
        super().setUp()
        recipe = yaml.safe_load((self.root / "build.yaml").read_text())
        recipe["layout"] = "dense"
        recipe["build"]["command"], recipe["complete"]["command"] = "build-dense-vcf", "complete-dense"
        del recipe["indexed_subsets"][0]["options"]
        (self.root / "build.yaml").write_text(yaml.safe_dump(recipe))
        # OGS-00009's rows are GRCh37 GWAS-VCFs; a later Increment may add GRCh38 ones.
        materialised = paths.build_manifest_path(STORE_ID, root=self.artifacts)
        materialised.write_text(materialised.read_text().replace("GRCh38", "GRCh37"))
        references = ["--byte-genome", GENOME, "--dbsnp", DBSNP]
        self.write_record("build", ["opengwasdb", "build-dense-vcf", "work/analyses.tsv", "store.partial",
                                    "--source-assembly", "hg19", *references])
        self.write_record("complete", ["opengwasdb", "complete-dense", "observed", "store.partial", *references,
                                       "--ld-panel", LD, "--ancestry", "EUR"])
        self.write_record("completion-indexed-subset-hm3", [
            "opengwasdb", "build-indexed-subset", "store", "hm3", "--variant-list", "/data/hm3.txt"])
        validation = yaml.safe_load((self.root / "validation.yaml").read_text())
        validation["observed"] = {"format_version": "0.4.0", "release_id": "completed"}
        (self.root / "validation.yaml").write_text(yaml.safe_dump(validation))
        self.info = {
            "store_id": STORE_ID, "release_id": "completed", "format_version": "0.4.0", "primary_layout": "dense",
            "completion_state": "reference_completed", "reference_assembly": "GRCh38", "cpra_normal_form": FORM,
            "fingerprint": FINGERPRINT,
            "provenance": {
                "reference_sequence": {**SEQUENCE, "path": GENOME, "sha256": "e" * 64},
                "dbsnp": {"build": "157", "reference": "GRCh38.p14", "table": TABLE,
                          "vcf": {"sha256": "c" * 64}, "merged": {"sha256": "d" * 64}},
                "completion": {"ld_panel_digest": SHA, "ld_panel_path": LD, "ancestry": "EUR"},
            },
        }

    def attest(self, *extra: str) -> tuple[int, str]:
        args = ["--attested-by", "Fixture Owner", "--reference-evidence", "the build's frozen receipt", *extra]
        for name, digest in DBSNP_PINS.items():
            args.extend(("--dbsnp-input-sha256", f"{name}={digest}"))
        with patch("ogstores.source_record.run_engine_json", return_value=self.info, create=True):
            return self.run_writer(*args)

    def test_it_attests_the_dbsnp_files_and_leaves_out_what_the_axis_pins(self) -> None:
        code, error = self.attest()
        self.assertEqual(code, 0, error)
        recorded = self.written()
        self.assertEqual(set(recorded), set(dense_attestation()))
        self.assertEqual(recorded["dbsnp_inputs"], DBSNP_PINS)
        self.assertIn("the build's frozen receipt", recorded["evidence"]["dbsnp_inputs"])
        self.assertEqual(recorded["indexed_subsets"], {
            "hm3": {"variant_list_path": "/data/hm3.txt", "overflow_only": "refuse"}})
        directory = self.root / "increments" / "0001"
        accept(directory)
        self.assertEqual(increment.check(self.load()), [])
        (directory / increment.SOURCE_RECORD_FILE).write_text(json.dumps({**recorded, "source_assembly": "GRCh38"}))
        accept(directory)
        self.assertTrue(any("does not take 'source_assembly' for a Dense Store" in e
                            for e in increment.check(self.load())))

    def test_it_refuses_a_pin_the_axis_replaces_another_layout_and_a_contradicted_record(self) -> None:
        def refused(expected: str, *extra: str) -> None:
            code, error = self.attest(*extra)
            self.assertEqual(code, 1)
            self.assertIn(expected, error)
            self.assertFalse((self.root / "increments/0001" / increment.SOURCE_RECORD_FILE).exists())

        refused("pinned by the Store's own Variant Axis", "--variant-reference-sha256", SHA)
        with patch.dict(self.info, {"primary_layout": "hybrid"}):
            refused("0.4.0 Dense release")
        with patch.dict(self.info["provenance"], {"build_inputs": {"dbsnp_inputs": {**DBSNP_PINS,
                                                                                   "dbsnp/snv_key.npy": "f" * 64}}}):
            refused("attested dbsnp_inputs disagrees")


if __name__ == "__main__":
    unittest.main()
