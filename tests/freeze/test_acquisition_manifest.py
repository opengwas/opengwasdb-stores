#!/usr/bin/env python3
"""Loading an Acquisition Manifest (issue #283, ADR 0036).

An Acquisition Manifest records what acquisition produced for a Source
Collection: per file, its location, size and checksum, and for a file
acquisition had to reformat, the original it came from with that original's
checksum and the tool that changed it. It records availability, never intent.
A valid manifest loads; a missing field, or a lineage entry without its
original checksum or tool, is refused. A region-filtered file (#300) adds the
region policy it was filtered to; a file filtered before its original was
checksummed records the original's size instead of its sha256.

Run from the repository root:
    python3 tests/freeze/test_acquisition_manifest.py
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from manifest_generation.acquisition_manifest import (
    ACQUISITION_MANIFEST,
    AcquisitionManifestError,
    load_acquisition_manifest,
)
from manifest_generation.connector_tsv import FreezeError, write_connector
from manifest_generation.source_inventory import sha256_file

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_ORIGINAL = "c" * 64

HEADER = (
    "source_analysis_id", "status", "location", "bytes", "sha256", "source_url",
    "sidecar_location", "sidecar_url", "sidecar_bytes", "error",
    "original_location", "original_sha256", "reformat_tool", "original_bytes", "fault", "repair",
    "repair_parameters", "region_policy",
    "source_probe_id", "members",
)

READY = {
    "source_analysis_id": "A1",
    "status": "ok",
    "location": "/mirror/A1.h.tsv.gz",
    "bytes": "100",
    "sha256": SHA_A,
    "source_url": "https://example.org/A1.h.tsv.gz",
    "sidecar_location": "/mirror/A1.h.tsv.gz-meta.yaml",
    "sidecar_url": "https://example.org/A1.h.tsv.gz-meta.yaml",
    "sidecar_bytes": "10",
}
#: Acquisition tried and recorded why there is no file: an availability fact.
UNAVAILABLE = {
    "source_analysis_id": "A2",
    "status": "missing_remote_harmonised_yaml",
}
#: A file acquisition split out of a provider's multi-Analysis original.
REFORMATTED = {
    "source_analysis_id": "A3",
    "status": "ok",
    "location": "/mirror/A3.tsv.gz",
    "bytes": "300",
    "sha256": SHA_B,
    "original_location": "/mirror/original/all-analyses.tsv.gz",
    "original_sha256": SHA_ORIGINAL,
    "reformat_tool": "split-by-analysis 1.2.0",
}
#: A complete signals-only region policy, as acquisition records it (#300).
SIGNALS_ONLY_POLICY = {
    "region_policy_id": "sig-trans-1mb_suggestive-leads",
    "association_coverage": "signals_only",
    "trans_flank_bp": 1000000,
    "significant_p": 5e-08,
    "suggestive_p": 1e-05,
    "suggestive_lead_min_distance_bp": 100000,
    "qc_panel": {"resource_id": "qc-panel-hg38", "sha256": "e" * 64},
}
#: The same policy with a cis flank around the Analysis's target.
CIS_POLICY = dict(
    SIGNALS_ONLY_POLICY,
    region_policy_id="cis-1mb_sig-trans-1mb_suggestive-leads",
    association_coverage="cis_and_signals",
    cis_flank_bp=1000000,
    target={"chromosome": "2", "start": 172555373, "end": 172628598},
)
#: A file acquisition filtered to a release's region policy, then deleted the original (#300).
FILTERED = {
    "source_analysis_id": "A4",
    "status": "ok",
    "location": "/mirror/filtered/A4.filtered.tsv.gz",
    "bytes": "40",
    "sha256": "d" * 64,
    "original_location": "/mirror/A4.h.tsv.gz",
    "original_sha256": "e" * 64,
    "reformat_tool": "manifest_generation.region_filter sha256:" + "f" * 64,
    "region_policy": json.dumps(SIGNALS_ONLY_POLICY, sort_keys=True, separators=(",", ":")),
}

#: A BESD file set several Analyses (probes) share: one location, the members'
#: own sizes and checksums, and the probe each Analysis reads (#291). ``bytes``
#: and ``sha256`` are the ``.besd`` member's, the file that holds the associations.
MEMBERS = {
    ".besd": {"bytes": 900, "sha256": "1" * 64},
    ".epi": {"bytes": 30, "sha256": "2" * 64},
    ".esi": {"bytes": 70, "sha256": "3" * 64},
}


def members_json(members=MEMBERS) -> str:
    return json.dumps(members, sort_keys=True, separators=(",", ":"))


def besd_row(analysis_id: str, probe: str, **overrides) -> dict:
    return {
        "source_analysis_id": analysis_id,
        "status": "ok",
        "location": "/mirror/pilot",
        "bytes": "900",
        "sha256": "1" * 64,
        "source_probe_id": probe,
        "members": members_json(),
        **overrides,
    }


def write_manifest(directory: Path, rows, header=HEADER) -> Path:
    path = directory / "acquisition.tsv"
    lines = ["\t".join(header)] + ["\t".join(row.get(column, "") for column in header) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class AcquisitionManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def assertRefused(self, rows, *fragments: str, header=HEADER) -> None:
        with self.assertRaises(AcquisitionManifestError) as caught:
            load_acquisition_manifest(write_manifest(self.tmp, rows, header=header))
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))

    # -- a valid manifest ---------------------------------------------------

    def test_valid_manifest_loads_with_its_identity(self) -> None:
        path = write_manifest(self.tmp, [READY, UNAVAILABLE, REFORMATTED])
        manifest = load_acquisition_manifest(path)
        self.assertEqual(manifest.sha256, sha256_file(path))
        self.assertEqual(manifest.bytes, path.stat().st_size)
        self.assertEqual([entry.source_analysis_id for entry in manifest.entries], ["A1", "A2", "A3"])
        ready = manifest.entry("A1")
        self.assertTrue(ready.ready)
        self.assertEqual((ready.location, ready.bytes, ready.sha256), ("/mirror/A1.h.tsv.gz", 100, SHA_A))
        self.assertEqual(ready.sidecar_bytes, 10)
        self.assertIsNone(manifest.entry("A2").bytes)
        self.assertIsNone(ready.lineage)
        self.assertFalse(manifest.entry("A2").ready)
        lineage = manifest.entry("A3").lineage
        self.assertEqual(
            (lineage.original_location, lineage.original_sha256, lineage.reformat_tool),
            ("/mirror/original/all-analyses.tsv.gz", SHA_ORIGINAL, "split-by-analysis 1.2.0"),
        )
        self.assertEqual(manifest.readiness_counts, {"missing_remote_harmonised_yaml": 1, "ok": 2})

    def test_only_the_required_columns_are_needed(self) -> None:
        header = ("source_analysis_id", "status", "location", "bytes", "sha256")
        manifest = load_acquisition_manifest(write_manifest(self.tmp, [READY], header=header))
        self.assertEqual(manifest.entry("A1").sidecar_location, "")
        self.assertIsNone(manifest.entry("A1").sidecar_bytes)

    def test_the_writer_refuses_a_missing_required_column(self) -> None:
        """One writer rule for both connector files: no required column is filled in silently."""
        with self.assertRaises(AcquisitionManifestError) as caught:
            write_connector(self.tmp / "w.tsv", ACQUISITION_MANIFEST, ("source_analysis_id", "status"), [UNAVAILABLE])
        self.assertIn("location", str(caught.exception))

    def test_refusal_is_a_freeze_error(self) -> None:
        self.assertTrue(issubclass(AcquisitionManifestError, FreezeError))

    # -- refusals: missing fields ---------------------------------------------

    def test_missing_required_column_is_refused(self) -> None:
        header = tuple(column for column in HEADER if column != "sha256")
        self.assertRefused([UNAVAILABLE], "sha256", header=header)

    def test_ready_file_missing_a_field_is_refused(self) -> None:
        for column in ("location", "bytes", "sha256"):
            with self.subTest(column=column):
                self.assertRefused([dict(READY, **{column: ""})], column, "A1")

    def test_entry_without_analysis_or_status_is_refused(self) -> None:
        self.assertRefused([dict(READY, source_analysis_id="")], "source_analysis_id")
        self.assertRefused([dict(READY, status="")], "status")

    def test_unknown_status_is_refused(self) -> None:
        self.assertRefused([dict(READY, status="downloaded")], "downloaded")

    def test_unknown_column_is_refused(self) -> None:
        self.assertRefused([READY], "seconds", header=HEADER + ("seconds",))

    def test_bad_size_or_checksum_is_refused(self) -> None:
        self.assertRefused([dict(READY, bytes="1.5e3")], "bytes")
        # A leading zero would not survive the round trip to an integer and back.
        self.assertRefused([dict(READY, bytes="0100")], "bytes")
        self.assertRefused([dict(READY, sha256="xyz")], "sha256")
        self.assertRefused([dict(READY, sidecar_bytes="ten")], "sidecar_bytes")

    # -- refusals: lineage ----------------------------------------------------

    def test_lineage_without_original_checksum_is_refused(self) -> None:
        self.assertRefused([dict(REFORMATTED, original_sha256="")], "original_sha256", "A3")

    def test_lineage_without_tool_is_refused(self) -> None:
        self.assertRefused([dict(REFORMATTED, reformat_tool="")], "reformat_tool", "A3")

    def test_lineage_without_original_location_is_refused(self) -> None:
        self.assertRefused([dict(REFORMATTED, original_location="")], "original_location", "A3")

    def test_lineage_on_a_file_acquisition_did_not_produce_is_refused(self) -> None:
        unavailable = dict(REFORMATTED, status="data_failed", location="", bytes="", sha256="")
        self.assertRefused([unavailable], "lineage", "A3")

    def test_a_repaired_file_records_its_fault_and_repair(self) -> None:
        repaired = dict(REFORMATTED, fault="rounded_se", repair="se_from_p")
        lineage = load_acquisition_manifest(write_manifest(self.tmp, [repaired])).entry("A3").lineage
        self.assertEqual((lineage.fault, lineage.repair), ("rounded_se", "se_from_p"))
        self.assertEqual(lineage.as_dict()["repair"], "se_from_p")
        self.assertRefused([dict(REFORMATTED, fault="rounded_se")], "fault", "repair")
        self.assertRefused([dict(REFORMATTED, repair="se_from_p")], "fault", "repair")
        without_original = dict(repaired, original_sha256="", original_bytes="100")
        self.assertRefused([without_original], "repair", "original_sha256")

    def test_a_counted_repair_records_the_parameters_its_copy_was_made_with(self) -> None:
        """A linear_0_1 copy's factor is 1/(k(1-k)): its k, bound to the copy, is what generation
        compares with the reviewed counts (#643)."""
        linear = dict(REFORMATTED, fault="linear_0_1", repair="linear_0_1",
                      repair_parameters='{"case_fraction":0.120660971}')
        lineage = load_acquisition_manifest(write_manifest(self.tmp, [linear])).entry("A3").lineage
        self.assertEqual(lineage.repair_parameters, {"case_fraction": 0.120660971})
        self.assertEqual(lineage.as_dict()["repair_parameters"], {"case_fraction": 0.120660971})
        cases = (
            (dict(linear, repair_parameters=""), None),
            (dict(linear, repair_parameters="{}"), "non-empty"),
            (dict(linear, repair_parameters='{"case_fraction":1.2}'), "below 1"),
            (dict(linear, repair_parameters='{"k":0.1}'), "name ['k']"),
            (dict(linear, repair_parameters='{"neff_expected":10}'), "case_fraction"),
            (dict(REFORMATTED, fault="neff", repair="neff_z_to_log_or", repair_parameters='{"case_fraction":0.5}'),
             "neff_expected"),
            (dict(REFORMATTED, repair_parameters='{"case_fraction":0.5}'), "names no repair"),
            (dict(REFORMATTED, fault="per_genotype_sd", repair="per_genotype_sd_standardised",
                  repair_parameters='{"neff_expected":10}'), "case_fraction"),
            (dict(REFORMATTED, fault="per_genotype_sd", repair="per_genotype_sd_lmor",
                  repair_parameters='{"neff_expected":10}'), "case_fraction"),
        )
        for row, fragment in cases:
            with self.subTest(fragment=fragment):
                if fragment is None:  # Written before #643: the gate refuses it at generation.
                    load_acquisition_manifest(write_manifest(self.tmp, [row]))
                else:
                    self.assertRefused([row], fragment, "A3")

    # -- region-filtered files (#300) ----------------------------------------

    def test_a_region_filtered_file_records_the_policy_it_was_filtered_to(self) -> None:
        lineage = load_acquisition_manifest(write_manifest(self.tmp, [FILTERED])).entry("A4").lineage
        self.assertEqual(lineage.region_policy, SIGNALS_ONLY_POLICY)
        self.assertEqual(lineage.as_dict()["region_policy"]["trans_flank_bp"], 1000000)
        cis = dict(FILTERED, region_policy=json.dumps(CIS_POLICY))
        self.assertEqual(load_acquisition_manifest(write_manifest(self.tmp, [cis])).entry("A4")
                         .lineage.region_policy["target"]["start"], 172555373)

    def test_the_retired_coverage_spelling_is_read_as_the_current_one(self) -> None:
        """`cis_plus_signals` is frozen evidence, so it is aliased on read and never rewritten (#341).

        Sun 2018's frozen Acquisition Manifest records it. A reader that gets the
        policy back, or compares it with a current config, sees one vocabulary.
        """
        frozen = dict(FILTERED, region_policy=json.dumps(dict(CIS_POLICY, association_coverage="cis_plus_signals")))
        lineage = load_acquisition_manifest(write_manifest(self.tmp, [frozen])).entry("A4").lineage
        self.assertEqual(lineage.region_policy["association_coverage"], "cis_and_signals")
        current = load_acquisition_manifest(
            write_manifest(self.tmp, [dict(FILTERED, region_policy=json.dumps(CIS_POLICY))])
        ).entry("A4").lineage
        self.assertEqual(lineage.region_policy, current.region_policy)

    def test_an_incomplete_region_policy_is_refused(self) -> None:
        """docs/spec/source-connectors.md: the thresholds, the QC panel and a cis policy's target."""
        def without(policy, *keys):
            return dict(FILTERED, region_policy=json.dumps({k: v for k, v in policy.items() if k not in keys}))

        for key in ("trans_flank_bp", "significant_p", "suggestive_p", "suggestive_lead_min_distance_bp",
                    "qc_panel"):
            with self.subTest(missing=key):
                self.assertRefused([without(SIGNALS_ONLY_POLICY, key)], "region_policy", key, "A4")
        for key in ("cis_flank_bp", "target"):
            with self.subTest(missing=key):
                self.assertRefused([without(CIS_POLICY, key)], "region_policy", key, "A4")
        for bad, fragment in (
            (dict(SIGNALS_ONLY_POLICY, qc_panel={"resource_id": "qc-panel-hg38"}), "qc_panel"),
            (dict(SIGNALS_ONLY_POLICY, qc_panel={"resource_id": "", "sha256": "e" * 64}), "qc_panel"),
            (dict(SIGNALS_ONLY_POLICY, trans_flank_bp=0), "trans_flank_bp"),
            (dict(SIGNALS_ONLY_POLICY, significant_p="5e-8"), "significant_p"),
            (dict(SIGNALS_ONLY_POLICY, suggestive_p=2), "suggestive_p"),
            (dict(CIS_POLICY, target={"chromosome": "2", "start": 10}), "target"),
            (dict(SIGNALS_ONLY_POLICY, cis_flank_bp=1000000), "cis_flank_bp"),
            (dict(SIGNALS_ONLY_POLICY, suggestive_flank_bp=1000000), "suggestive_min_maf"),
            (dict(SIGNALS_ONLY_POLICY, suggestive_min_maf=0.01), "suggestive_flank_bp"),
            (dict(SIGNALS_ONLY_POLICY, suggestive_flank_bp=1000000, suggestive_min_maf=0.6), "suggestive_min_maf"),
        ):
            with self.subTest(bad=fragment):
                self.assertRefused([dict(FILTERED, region_policy=json.dumps(bad))], fragment, "A4")

    def test_a_region_policy_that_is_not_a_policy_is_refused(self) -> None:
        self.assertRefused([dict(FILTERED, region_policy="sig-trans")], "region_policy", "not JSON")
        self.assertRefused([dict(FILTERED, region_policy="[1]")], "not a JSON object")
        self.assertRefused(
            [dict(FILTERED, region_policy='{"region_policy_id":"x","association_coverage":"cis"}')],
            "association_coverage", "'cis'",
        )
        self.assertRefused(
            [dict(FILTERED, region_policy='{"association_coverage":"signals_only"}')],
            "region_policy_id",
        )

    def test_an_original_filtered_before_it_was_checksummed_records_its_size(self) -> None:
        legacy = dict(FILTERED, original_sha256="", original_bytes="404189760")
        lineage = load_acquisition_manifest(write_manifest(self.tmp, [legacy])).entry("A4").lineage
        self.assertEqual((lineage.original_sha256, lineage.original_bytes), ("", 404189760))
        self.assertRefused([dict(FILTERED, original_sha256="")], "original_sha256", "A4")
        self.assertRefused([dict(legacy, original_bytes="4e8")], "original_bytes")

    # -- refusals: duplicates -------------------------------------------------

    def test_duplicate_analysis_is_refused(self) -> None:
        self.assertRefused([READY, dict(READY, location="/mirror/other.tsv.gz")], "duplicate", "A1")

    def test_duplicate_file_is_refused(self) -> None:
        self.assertRefused(
            [READY, dict(REFORMATTED, location=READY["location"])], "duplicate", READY["location"]
        )

    def test_a_sidecar_that_is_another_entrys_file_is_refused(self) -> None:
        self.assertRefused(
            [READY, dict(REFORMATTED, location=READY["sidecar_location"])],
            "duplicate", READY["sidecar_location"],
        )

    # -- a file set several Analyses claim (#291) -----------------------------

    def test_a_file_set_claimed_by_many_analyses_loads_with_its_members(self) -> None:
        manifest = load_acquisition_manifest(write_manifest(self.tmp, [
            besd_row("P1::blood", "P1"), besd_row("P2::blood", "P2"), READY,
        ]))
        first, second = manifest.entry("P1::blood"), manifest.entry("P2::blood")
        self.assertEqual((first.location, second.location), ("/mirror/pilot", "/mirror/pilot"))
        self.assertEqual((first.source_probe_id, second.source_probe_id), ("P1", "P2"))
        self.assertEqual(first.members, MEMBERS)
        self.assertEqual((first.bytes, first.sha256), (900, "1" * 64))
        self.assertIsNone(manifest.entry("A1").members)
        self.assertEqual(manifest.entry("A1").source_probe_id, "")

    def test_a_probe_claimed_twice_in_one_file_set_is_refused(self) -> None:
        self.assertRefused(
            [besd_row("P1::blood", "P1"), besd_row("P1::muscle", "P1")],
            "duplicate", "P1", "/mirror/pilot",
        )

    def test_a_member_file_whose_sha256_changed_is_refused_by_name(self) -> None:
        changed = {**MEMBERS, ".esi": {"bytes": 70, "sha256": "9" * 64}}
        self.assertRefused(
            [besd_row("P1::blood", "P1"), besd_row("P2::blood", "P2", members=members_json(changed))],
            "/mirror/pilot", ".esi", "sha256",
        )

    def test_a_file_set_needs_all_three_members_a_probe_and_a_matching_data_member(self) -> None:
        two = {key: value for key, value in MEMBERS.items() if key != ".epi"}
        self.assertRefused([besd_row("P1::blood", "P1", members=members_json(two))], "members", ".epi")
        self.assertRefused([besd_row("P1::blood", "P1", source_probe_id="")], "source_probe_id")
        self.assertRefused([besd_row("P1::blood", "P1", members="")], "members")
        self.assertRefused(
            [besd_row("P1::blood", "P1", sha256="8" * 64)], "sha256", ".besd",
        )
        self.assertRefused([besd_row("P1::blood", "P1", bytes="901")], "bytes", ".besd")
        self.assertRefused([besd_row("P1::blood", "P1", members="not json")], "members", "JSON")

    def test_a_plain_file_still_may_not_be_shared(self) -> None:
        self.assertRefused([READY, dict(UNAVAILABLE, source_analysis_id="A9", status="ok",
                                        location=READY["location"], bytes="1", sha256=SHA_B)],
                           "duplicate", READY["location"])


class LegacyOpenGwasChainTest(unittest.TestCase):
    """The legacy OpenGWAS writer follows a file back to its VCF, checksum by checksum (#647).

    Each step's record sits beside the file it wrote: a lift's ``.conversion.json``, a panel
    fill's ``.frequency.json``, a repair's ``.repair.json``. A copy with its frequencies dropped
    has no record and is checked row by row against the lifted file it came from.
    """

    HEADER = "chromosome\tbase_pair_location\teffect_allele_frequency\tbeta\n"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def gz(self, path: Path, rows: list[str]) -> str:
        import gzip

        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as out:
            out.write(self.HEADER + "".join(rows))
        return sha256_file(path)

    def record(self, path: Path, **fields) -> Path:
        path.write_text(json.dumps(fields), encoding="utf-8")
        return path

    def lifted(self, name: str = "ieu-x-1") -> tuple[Path, str]:
        vcf = self.root / "vcf" / f"{name}.vcf.gz"
        vcf.parent.mkdir(parents=True, exist_ok=True)
        vcf.write_bytes(b"a legacy VCF")
        self.vcf_sha = sha256_file(vcf)
        lifted = self.root / "ieu-ab" / f"{name}.h.tsv.gz"
        sha = self.gz(lifted, ["1\t100\t0.2\t0.1\n", "1\t200\t0.3\t-0.1\n"])
        self.record(lifted.parent / f"{name}.conversion.json", analysis_id=name, converter_version=1,
                    tools="bcftools 1.22; liftover plugin 2024-09-27", grch37_sha256="3" * 64,
                    grch38_sha256="8" * 64, chain_sha256="c" * 64, source_file=str(vcf),
                    source_sha256=self.vcf_sha, output_file=str(lifted), output_sha256=sha, output_bytes=1,
                    rows_read=3, rows_written=2, rows_lost=1, lost_by_reason={"UnmappedAnchors": 1})
        return lifted, sha

    def filled(self, source: Path, source_sha: str, **extra) -> tuple[Path, str]:
        filled = self.root / "panel-frequency" / "ieu-ab" / source.name
        sha = self.gz(filled, ["1\t100\t0.25\t0.1\n", "1\t200\t0.31\t-0.1\n"])
        self.record(filled.parent / source.name.replace(".h.tsv.gz", ".frequency.json"), panel_id="OGL-00007",
                    panel_sha256="a" * 64, filler_version=1, source_file=str(source), source_sha256=source_sha,
                    output_file=str(filled), output_sha256=sha, **extra)
        return filled, sha

    def repaired(self, source: Path, source_sha: str) -> tuple[Path, str]:
        repaired = self.root / "repaired" / source.name
        sha = self.gz(repaired, ["1\t100\t0.25\t0.1\n", "1\t200\t0.31\t-0.12\n"])
        self.record(repaired.parent / source.name.replace(".h.tsv.gz", ".repair.json"), fault="rounded_se",
                    repair="se_from_p", repair_tool="manifest_generation.source_repair", repair_tool_version="5",
                    source_file=str(source), source_sha256=source_sha, output_file=str(repaired),
                    output_sha256=sha)
        return repaired, sha

    def test_a_repaired_panel_fill_names_the_fill_as_its_original_and_keeps_every_step(self) -> None:
        from manifest_generation.providers.opengwas.write_acquisition_manifest import acquire_one

        lifted, lifted_sha = self.lifted()
        filled, filled_sha = self.filled(lifted, lifted_sha)
        repaired, _ = self.repaired(filled, filled_sha)
        acquired = acquire_one("ieu-x-1", str(repaired))
        self.assertEqual(acquired.row["status"], "ok", acquired.row.get("error"))
        self.assertEqual((acquired.row["original_location"], acquired.row["original_sha256"]), (str(filled), filled_sha))
        self.assertEqual((acquired.row["fault"], acquired.row["repair"]), ("rounded_se", "se_from_p"))
        self.assertEqual([step["step"] for step in acquired.derivation], ["lift", "panel_frequency", "repair"])
        self.assertEqual(acquired.derivation[0]["inputs"][0]["sha256"], self.vcf_sha)
        # A fill recorded before --fill-gaps (#649) filled every row.
        self.assertIs(acquired.derivation[1]["fill_gaps"], False)

    def test_a_lifted_then_filled_file_carries_its_lift(self) -> None:
        from manifest_generation.providers.opengwas.write_acquisition_manifest import acquire_one

        lifted, lifted_sha = self.lifted()
        filled, _ = self.filled(lifted, lifted_sha, fill_gaps=True)
        row = acquire_one("ieu-x-1", str(filled)).row
        self.assertEqual(row["status"], "ok", row.get("error"))
        self.assertEqual(row["original_sha256"], self.vcf_sha)
        self.assertIn("then panel_frequency", row["reformat_tool"])
        self.assertEqual(json.loads(row["lift"])["chain_sha256"], "c" * 64)

    def test_a_step_whose_input_changed_since_its_record_is_a_checksum_mismatch(self) -> None:
        from manifest_generation.providers.opengwas.write_acquisition_manifest import acquire_one

        lifted, lifted_sha = self.lifted()
        filled, _ = self.filled(lifted, "f" * 64)
        row = acquire_one("ieu-x-1", str(filled)).row
        self.assertEqual(row["status"], "checksum_mismatch")
        self.assertIn("f" * 64, row["error"])

    def test_an_earlier_file_changed_since_its_record_is_not_ready(self) -> None:
        """The records still agree with each other; the bytes do not (#647 review)."""
        from manifest_generation.providers.opengwas.write_acquisition_manifest import acquire_one

        lifted, lifted_sha = self.lifted()
        filled, filled_sha = self.filled(lifted, lifted_sha)
        repaired, _ = self.repaired(filled, filled_sha)
        self.gz(lifted, ["1\t100\t0.2\t0.1\n", "1\t200\t0.3\t-0.5\n"])
        row = acquire_one("ieu-x-1", str(repaired)).row
        self.assertEqual(row["status"], "checksum_mismatch")
        self.assertIn(str(lifted), row["error"])
        (self.root / "vcf" / "ieu-x-1.vcf.gz").write_bytes(b"another VCF")
        lifted, lifted_sha = self.lifted()
        (self.root / "vcf" / "ieu-x-1.vcf.gz").unlink()
        row = acquire_one("ieu-x-1", str(lifted)).row
        self.assertEqual(row["status"], "missing_file")
        self.assertIn("vcf", row["error"])

    def test_each_file_is_hashed_once_and_a_refresh_hashes_only_what_changed(self) -> None:
        from unittest import mock

        from manifest_generation import file_lineage
        from manifest_generation.providers.opengwas import write_acquisition_manifest as writer

        lifted, lifted_sha = self.lifted()
        filled, _ = self.filled(lifted, lifted_sha)
        cache_path = self.root / "hashes.tsv"
        hashed: list[str] = []
        real = file_lineage.sha256_file

        def counting(path):
            if not str(path).endswith(".json"):  # records are hashed into the lineage, not cached
                hashed.append(str(path))
            return real(path)

        expected = sorted([str(filled), str(lifted), str(self.root / "vcf" / "ieu-x-1.vcf.gz")])
        # The hashing is the shared lineage module's (#647), which every collection's writer uses.
        with mock.patch.object(file_lineage, "sha256_file", counting):
            cache = writer.HashCache(cache_path)
            rows = writer.acquire_all([("ieu-x-1", str(filled)), ("ieu-x-2", str(filled))], cache, workers=4)
            cache.save()
            self.assertEqual([r.row["status"] for r in rows], ["ok", "ok"])
            self.assertEqual(sorted(hashed), expected)  # two studies, one file: hashed once
            hashed.clear()
            writer.acquire_all([("ieu-x-1", str(filled))], writer.HashCache(cache_path), workers=2)
            self.assertEqual(hashed, [])
            os.utime(lifted, ns=(1, 1))
            cache = writer.HashCache(cache_path)
            writer.acquire_all([("ieu-x-1", str(filled))], cache, workers=2)
            cache.save()
            self.assertEqual(hashed, [str(lifted)])
            # Another file of the same size restored at the path with its mtime kept: a new inode
            # and ctime, so it is hashed again, never taken for the old one (#647 review 2).
            hashed.clear()
            stat = lifted.stat()
            other = lifted.with_name("restored.tmp")
            other.write_bytes(bytes(b ^ 1 for b in lifted.read_bytes()))
            os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            other.replace(lifted)
            self.assertEqual((lifted.stat().st_size, lifted.stat().st_mtime_ns), (stat.st_size, stat.st_mtime_ns))
            writer.acquire_all([("ieu-x-1", str(filled))], writer.HashCache(cache_path), workers=2)
            self.assertEqual(hashed, [str(lifted)])
            # An entry an older cache wrote, keyed by path, size and mtime alone, is read again.
            hashed.clear()
            stat = lifted.stat()
            cache_path.write_text(f"path\tsize\tmtime_ns\tsha256\n{lifted}\t{stat.st_size}\t{stat.st_mtime_ns}\t"
                                  f"{real(lifted)}\n", encoding="utf-8")
            cache = writer.HashCache(cache_path)
            self.assertEqual(cache.entries, {})
            self.assertEqual(cache.hash_all([str(lifted)], workers=1), {str(lifted): real(lifted)})
            self.assertEqual(hashed, [str(lifted)])

    def test_a_frequency_dropped_copy_is_checked_row_by_row_against_its_lifted_file(self) -> None:
        from manifest_generation.providers.opengwas.write_acquisition_manifest import acquire_one

        lifted, _ = self.lifted()
        dropped = self.root / "frequency-dropped" / lifted.name
        self.gz(dropped, ["1\t100\tNA\t0.1\n", "1\t200\tNA\t-0.1\n"])
        acquired = acquire_one("ieu-x-1", str(dropped))
        self.assertEqual(acquired.row["status"], "ok", acquired.row.get("error"))
        self.assertEqual([step["step"] for step in acquired.derivation], ["lift", "drop_frequency"])
        self.assertEqual(acquired.derivation[1]["verified_rows"], 2)
        # The step cites the study's own note where there is one, else the folder's.
        for note in ("README.txt", "README-ieu-x-1.txt"):
            (dropped.parent / note).write_text(note, encoding="utf-8")
            self.assertEqual(acquire_one("ieu-x-1", str(dropped)).derivation[1]["record"], str(dropped.parent / note))
        (dropped.parent / "README-ieu-x-2.txt").write_text("another study's", encoding="utf-8")
        (dropped.parent / "README-ieu-x-1.txt").unlink()
        self.assertEqual(acquire_one("ieu-x-1", str(dropped)).derivation[1]["record"], str(dropped.parent / "README.txt"))
        self.gz(dropped, ["1\t100\tNA\t0.1\n", "1\t200\tNA\t-0.2\n"])
        row = acquire_one("ieu-x-1", str(dropped)).row
        self.assertEqual(row["status"], "error")
        self.assertIn("line 3", row["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
