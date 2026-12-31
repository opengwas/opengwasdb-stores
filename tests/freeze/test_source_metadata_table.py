#!/usr/bin/env python3
"""Loading a Source Metadata Table (issue #283, ADR 0036).

A Source Metadata Table is the per-Analysis source metadata a Source Collection
supplies in one canonical set of columns. Its rows are the intended membership,
so the loader is a gate: a valid table loads, and an unknown column, a missing
required value or a value outside the contract's vocabulary is refused rather
than carried into a frozen Source Inventory.

Run from the repository root:
    python3 tests/freeze/test_source_metadata_table.py
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from manifest_generation.connector_tsv import FreezeError, write_connector
from manifest_generation.source_inventory import InventoryError, sha256_file
from manifest_generation.source_metadata_table import (
    SOURCE_METADATA_TABLE,
    SourceMetadataTableError,
    load_source_metadata_table,
)
from ogstores.bundle import SUPERPOPULATIONS

VALID_HEADER = (
    "source_analysis_id",
    "source_trait_label",
    "source_trait_ontology_id",
    "source_trait_ontology_label",
    "source_ancestry_label",
    "source_superpopulation",
    "study_design",
    "declared_effect_scale",
    "sample_size",
    "n_cases",
    "n_controls",
    "source_genome_build",
    "publication_pmid",
    "first_author",
    "license",
    "store_key",
)

VALID_ROWS = (
    {
        "source_analysis_id": "GCST90000001",
        "source_trait_label": "Height",
        "source_trait_ontology_id": "http://www.ebi.ac.uk/efo/EFO_0004339",
        "source_trait_ontology_label": "body height",
        "source_ancestry_label": "European",
        "source_superpopulation": "EUR",
        "study_design": "quantitative",
        "declared_effect_scale": "sd",
        "sample_size": "1000",
        "n_cases": "",
        "n_controls": "",
        "source_genome_build": "GRCh38",
        "publication_pmid": "123",
        "first_author": "Doe J",
        "license": "EBI GWAS Catalog terms of use",
        "store_key": "hybrid__European",
    },
    {
        "source_analysis_id": "GCST90000002",
        "source_trait_label": "Type 2 diabetes",
        "source_trait_ontology_id": "",
        "source_trait_ontology_label": "",
        # A Source Ancestry Label the tracked map cannot translate: the label is
        # provenance and stays, the super-population is simply absent.
        "source_ancestry_label": "Multiple/Mixed",
        "source_superpopulation": "",
        "study_design": "case-control",
        "declared_effect_scale": "",
        "sample_size": "3000",
        "n_cases": "1000",
        "n_controls": "2000",
        "source_genome_build": "GRCh38",
        "publication_pmid": "456",
        "first_author": "Roe R",
        "license": "EBI GWAS Catalog terms of use",
        "store_key": "hybrid__Multiple-Mixed",
    },
)


def write_table(directory: Path, rows, header=VALID_HEADER, name: str = "table.tsv") -> Path:
    path = directory / name
    lines = ["\t".join(header)]
    for row in rows:
        lines.append("\t".join(row.get(column, "") for column in header))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def with_value(column: str, value: str, index: int = 0):
    rows = [dict(row) for row in VALID_ROWS]
    rows[index][column] = value
    return rows


class SourceMetadataTableTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def assertRefused(self, path: Path, *fragments: str) -> None:
        with self.assertRaises(SourceMetadataTableError) as caught:
            load_source_metadata_table(path)
        message = str(caught.exception)
        for fragment in fragments:
            self.assertIn(fragment, message)

    # -- a valid table ------------------------------------------------------

    def test_valid_table_loads_with_its_identity(self) -> None:
        path = write_table(self.tmp, VALID_ROWS)
        table = load_source_metadata_table(path)
        self.assertEqual(table.path, path)
        self.assertEqual(table.sha256, sha256_file(path))
        self.assertEqual(table.bytes, path.stat().st_size)
        self.assertEqual(table.columns, VALID_HEADER)
        self.assertEqual(table.analysis_ids, ("GCST90000001", "GCST90000002"))
        self.assertEqual(table.row("GCST90000002")["n_cases"], "1000")
        # Values are carried verbatim: no number is reformatted.
        self.assertEqual(table.row("GCST90000001")["sample_size"], "1000")

    def test_only_the_required_columns_are_needed(self) -> None:
        path = write_table(
            self.tmp, [{"source_analysis_id": "A1"}], header=("source_analysis_id",)
        )
        table = load_source_metadata_table(path)
        self.assertEqual(table.analysis_ids, ("A1",))

    def test_target_columns_are_canonical(self) -> None:
        """Sun 2018's protein targets: SomaScan SeqId, gene symbol, Ensembl gene, GRCh38 span."""
        header = (
            "source_analysis_id", "source_trait_label", "target_assay_id", "target_symbol",
            "target_ensembl_gene_id", "target_chromosome", "target_start", "target_end",
            "tissue", "context",
        )
        row = {
            "source_analysis_id": "GCST005806",
            "source_trait_label": "PDK1 levels",
            "target_assay_id": "5227-60",
            "target_symbol": "PDK1",
            "target_ensembl_gene_id": "ENSG00000152256",
            "target_chromosome": "2",
            "target_start": "172555373",
            "target_end": "172628598",
            "tissue": "plasma",
            "context": "SomaScan",
        }
        table = load_source_metadata_table(write_table(self.tmp, [row], header=header))
        self.assertEqual(table.row("GCST005806")["target_symbol"], "PDK1")

    def test_a_probe_level_table_names_the_probe_each_analysis_reads(self) -> None:
        """eQTLGen (#291): one study, one Analysis per probe, the study's sample size on each."""
        header = (
            "source_analysis_id", "source_probe_id", "source_trait_label", "study_design",
            "sample_size", "tissue",
        )
        rows = [
            {"source_analysis_id": "ENSG00000175445", "source_probe_id": "ENSG00000175445",
             "source_trait_label": "ENSG00000175445", "study_design": "quantitative",
             "sample_size": "31684", "tissue": "whole_blood"},
            {"source_analysis_id": "ENSG00000134243", "source_probe_id": "ENSG00000134243",
             "source_trait_label": "ENSG00000134243", "study_design": "quantitative",
             "sample_size": "31684", "tissue": "whole_blood"},
        ]
        table = load_source_metadata_table(write_table(self.tmp, rows, header=header))
        self.assertEqual(table.row("ENSG00000134243")["source_probe_id"], "ENSG00000134243")
        self.assertEqual(table.row("ENSG00000175445")["sample_size"], "31684")

    def test_the_writer_writes_canonical_order_and_the_reader_reads_it_back(self) -> None:
        path = self.tmp / "written.tsv"
        write_connector(path, SOURCE_METADATA_TABLE, ("study_design", "source_analysis_id"),
                        [{"source_analysis_id": "A1", "study_design": "quantitative"}])
        self.assertEqual(path.read_text(encoding="utf-8"), "source_analysis_id\tstudy_design\nA1\tquantitative\n")
        self.assertEqual(load_source_metadata_table(path).analysis_ids, ("A1",))

    def test_the_writer_refuses_a_missing_required_or_unknown_column(self) -> None:
        with self.assertRaises(SourceMetadataTableError):
            write_connector(self.tmp / "w.tsv", SOURCE_METADATA_TABLE, ("study_design",), [])
        with self.assertRaises(SourceMetadataTableError):
            write_connector(self.tmp / "w.tsv", SOURCE_METADATA_TABLE, ("source_analysis_id", "STUDY"), [])

    # -- refusals: shape ----------------------------------------------------

    def test_unknown_column_is_refused(self) -> None:
        header = VALID_HEADER + ("STUDY.ACCESSION",)
        self.assertRefused(write_table(self.tmp, VALID_ROWS, header=header), "unknown column", "STUDY.ACCESSION")

    def test_missing_required_column_is_refused(self) -> None:
        header = tuple(column for column in VALID_HEADER if column != "source_analysis_id")
        self.assertRefused(write_table(self.tmp, VALID_ROWS, header=header), "source_analysis_id")

    def test_missing_required_value_is_refused(self) -> None:
        self.assertRefused(
            write_table(self.tmp, with_value("source_analysis_id", "", index=1)),
            "source_analysis_id", "line 3",
        )

    def test_duplicate_analysis_is_refused(self) -> None:
        rows = [dict(VALID_ROWS[0]), dict(VALID_ROWS[0])]
        self.assertRefused(write_table(self.tmp, rows), "duplicate", "GCST90000001")

    def test_duplicate_header_column_is_refused(self) -> None:
        header = VALID_HEADER + ("store_key",)
        self.assertRefused(write_table(self.tmp, VALID_ROWS, header=header), "store_key")

    def test_empty_table_is_refused(self) -> None:
        self.assertRefused(write_table(self.tmp, []), "no rows")

    def test_padded_value_is_refused(self) -> None:
        """An adapter writes the table; a padded cell is an adapter defect, not data to trim."""
        self.assertRefused(write_table(self.tmp, with_value("source_trait_label", "Height ")), "whitespace")

    def test_ragged_row_is_refused(self) -> None:
        path = write_table(self.tmp, VALID_ROWS)
        path.write_text(path.read_text(encoding="utf-8") + "GCST3\tToo short\n", encoding="utf-8")
        self.assertRefused(path, "line 4")

    def test_missing_file_is_refused(self) -> None:
        self.assertRefused(self.tmp / "absent.tsv", "not found")

    def test_refusal_is_a_freeze_error(self) -> None:
        """A table refusal stops a freeze, and the inventory commands report it."""
        self.assertTrue(issubclass(SourceMetadataTableError, FreezeError))
        self.assertTrue(issubclass(FreezeError, InventoryError))

    # -- refusals: vocabulary -----------------------------------------------

    def test_superpopulation_uses_the_contract_vocabulary(self) -> None:
        self.assertEqual(SUPERPOPULATIONS, ("AFR", "AMR", "EAS", "EUR", "MID", "NAF", "SAS"))
        for code in SUPERPOPULATIONS:
            load_source_metadata_table(write_table(self.tmp, with_value("source_superpopulation", code)))
        self.assertRefused(
            write_table(self.tmp, with_value("source_superpopulation", "European")),
            "source_superpopulation", "European",
        )

    def test_declared_effect_scale_uses_the_contract_vocabulary(self) -> None:
        for scale in ("sd", "log_or", "log_hazard"):
            load_source_metadata_table(write_table(self.tmp, with_value("declared_effect_scale", scale)))
        self.assertRefused(
            write_table(self.tmp, with_value("declared_effect_scale", "logOR")),
            "declared_effect_scale", "logOR",
        )

    def test_study_design_vocabulary(self) -> None:
        self.assertRefused(
            write_table(self.tmp, with_value("study_design", "binary")), "study_design", "binary"
        )

    def test_genome_build_vocabulary(self) -> None:
        self.assertRefused(
            write_table(self.tmp, with_value("source_genome_build", "hg38")), "source_genome_build", "hg38"
        )

    def test_numbers_must_be_numbers(self) -> None:
        self.assertRefused(write_table(self.tmp, with_value("sample_size", "NA")), "sample_size", "NA")
        self.assertRefused(write_table(self.tmp, with_value("publication_pmid", "PMID123")), "publication_pmid")

    def test_case_counts_only_for_case_control(self) -> None:
        """Zero is a real count: writing it where counts do not apply is refused (#133)."""
        self.assertRefused(write_table(self.tmp, with_value("n_cases", "0")), "n_cases", "case-control")

    def test_ontology_label_needs_its_identifier(self) -> None:
        self.assertRefused(
            write_table(self.tmp, with_value("source_trait_ontology_label", "diabetes", index=1)),
            "source_trait_ontology_label",
        )

    def test_target_coordinates_are_checked(self) -> None:
        header = ("source_analysis_id", "target_chromosome", "target_start", "target_end", "target_ensembl_gene_id")
        good = {"source_analysis_id": "A1", "target_chromosome": "X", "target_start": "10",
                "target_end": "20", "target_ensembl_gene_id": "ENSG00000152256"}
        load_source_metadata_table(write_table(self.tmp, [good], header=header))
        for column, value, fragment in (
            ("target_chromosome", "chr2", "target_chromosome"),
            ("target_start", "30", "target_start"),
            ("target_end", "", "target_end"),
            ("target_ensembl_gene_id", "PDK1", "target_ensembl_gene_id"),
        ):
            with self.subTest(column=column):
                bad = dict(good, **{column: value})
                self.assertRefused(write_table(self.tmp, [bad], header=header), fragment)

    def test_target_annotation_records_how_the_target_was_resolved(self) -> None:
        """The MHC flag, the resolution method, the rows it came from, and an aggregate assay (#300).

        GCST90240123 measures the seven-member 14-3-3 family under one SeqId,
        whose coordinates SomaScan.db maps to YWHAH: an aggregate.
        """
        header = (
            "source_analysis_id", "target_assay_id", "target_symbol", "target_ensembl_gene_id",
            "target_chromosome", "target_start", "target_end", "target_mhc", "target_is_aggregate",
            "target_resolution_method", "target_rows",
        )
        good = {
            "source_analysis_id": "GCST90240123", "target_assay_id": "4707-50", "target_symbol": "YWHAH",
            "target_ensembl_gene_id": "ENSG00000128245", "target_chromosome": "22",
            "target_start": "31944465", "target_end": "31957603", "target_mhc": "false",
            "target_is_aggregate": "true", "target_resolution_method": "somascan_db_seqid",
            "target_rows": "1",
        }
        table = load_source_metadata_table(write_table(self.tmp, [good], header=header))
        self.assertEqual(table.row("GCST90240123")["target_is_aggregate"], "true")
        for column, value, fragment in (
            ("target_mhc", "FALSE", "target_mhc"),
            ("target_is_aggregate", "1", "target_is_aggregate"),
            ("target_rows", "0", "target_rows"),
            ("target_assay_id", "", "target_assay_id"),
        ):
            with self.subTest(column=column):
                bad = dict(good, **{column: value})
                self.assertRefused(write_table(self.tmp, [bad], header=header), fragment)

    def test_every_problem_is_reported_at_once(self) -> None:
        rows = with_value("study_design", "binary")
        rows[1]["source_superpopulation"] = "Europe"
        self.assertRefused(write_table(self.tmp, rows), "study_design", "source_superpopulation")


class LegacyOpenGwasAdapterTest(unittest.TestCase):
    """The legacy OpenGWAS adapter: the data session's snapshot -> Source Metadata Table (#647).

    The splice list's ``in`` studies are the rows; the legacy JSON, then the public catalogue,
    then a found PubMed ID of ``sure`` or ``likely`` confidence supply the facts. A value the
    source does not give stays missing and is listed, never defaulted.
    """

    SPLICE = {"set": "ieu", "status": "in", "unit": ""}
    LEGACY = {"json": "yes", "ncase": "", "ncontrol": "", "sample_size": "", "population": "European",
              "pmid": "", "doi": "", "author": "", "consortium": "", "ontology": "", "year": "", "sex": "",
              "unit": "", "trait": ""}

    def snapshot(self, splice, legacy, triage=(), papers=(), pmids=()):
        from manifest_generation.providers.opengwas.legacy_inputs import Snapshot

        return Snapshot(Path("/fixture"), {"taken_on": "2026-12-27"}, "0" * 64, {
            "splice-list.tsv": [{**self.SPLICE, **row} for row in splice],
            "ieu-ab-legacy-metadata.tsv": [{**self.LEGACY, **row} for row in legacy],
            "ieu-ab-triage.tsv": list(triage), "ieu-b-papers.tsv": list(papers),
            "pmids.tsv": [{"basis": "found", **row} for row in pmids]})

    def derive(self, *args, **kwargs):
        from manifest_generation.providers.opengwas.source_metadata_adapter import legacy_metadata
        from manifest_generation.source_ancestry import load_source_label_translation
        from manifest_generation import REPO_ROOT

        return legacy_metadata(self.snapshot(*args, **kwargs), load_source_label_translation(REPO_ROOT))

    def test_ontology_lists_on_either_separator_become_curies(self) -> None:
        derived = self.derive([{"analysis_id": "ieu-a-1"}, {"analysis_id": "ieu-a-2"}],
                              [{"id": "ieu-a-1", "ontology": "EFO:0003761;MONDO_0002009"},
                               {"id": "ieu-a-2", "ontology": "EFO_0004465"}])
        self.assertEqual([row["source_trait_ontology_id"] for row in derived.rows],
                         ["EFO:0003761, MONDO:0002009", "EFO:0004465"])

    def test_a_pubmed_id_of_0_is_none_and_only_a_sure_or_likely_find_fills_it(self) -> None:
        derived = self.derive(
            [{"analysis_id": "ieu-b-1"}, {"analysis_id": "ieu-b-2"}],
            [{"id": "ieu-b-1", "pmid": "0"}, {"id": "ieu-b-2", "pmid": "NA"}],
            papers=[{"id": "ieu-b-1", "pmid": "123", "confidence": "likely"},
                    {"id": "ieu-b-2", "pmid": "456", "confidence": "check"}])
        self.assertEqual([row["publication_pmid"] for row in derived.rows], ["123", ""])
        self.assertEqual(derived.from_papers, {"ieu-b-1": "likely"})
        self.assertEqual(derived.missing["publication_pmid"], ["ieu-b-2"])

    def test_the_reviewed_pmids_fill_only_what_is_still_missing_and_a_malformed_one_is_refused(self) -> None:
        """reviewed-rows/legacy/pmids.tsv: a sure or likely PubMed ID for a study that has none (#647)."""
        splice = [{"analysis_id": f"ieu-b-{n}"} for n in (1, 2, 3)]
        legacy = [{"id": "ieu-b-1", "pmid": "111"}, {"id": "ieu-b-2"}, {"id": "ieu-b-3"}]
        derived = self.derive(splice, legacy, pmids=[
            {"analysis_id": "ieu-b-1", "pmid": "999", "confidence": "sure"},
            {"analysis_id": "ieu-b-2", "pmid": "222", "confidence": "likely"},
            {"analysis_id": "ieu-b-3", "pmid": "333", "confidence": "check"}])
        self.assertEqual([row["publication_pmid"] for row in derived.rows], ["111", "222", ""])
        self.assertEqual(derived.from_reviewed_pmids, {"ieu-b-2": "likely"})
        self.assertEqual(derived.missing["publication_pmid"], ["ieu-b-3"])
        for rows, message in (
            ([{"analysis_id": "ieu-b-2", "pmid": "PMC22", "confidence": "sure"}], "'PMC22' is not a positive integer"),
            ([{"analysis_id": "ieu-b-2", "pmid": "2", "confidence": "sure"}] * 2, "ieu-b-2 is listed twice"),
            ([{"analysis_id": "ieu-b-9", "pmid": "9", "confidence": "sure"}], "ieu-b-9 is not on the splice list"),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, re.escape(message)):
                self.derive(splice, legacy, pmids=rows)
        with self.assertRaisesRegex(ValueError, "ieu-b-2: pmids.tsv gives 222, ieu-b-papers.tsv 555"):
            self.derive(splice, legacy, papers=[{"id": "ieu-b-2", "pmid": "555", "confidence": "sure"}],
                        pmids=[{"analysis_id": "ieu-b-2", "pmid": "222", "confidence": "likely"}])

    def test_case_control_needs_both_counts_and_a_missing_n_is_their_sum(self) -> None:
        derived = self.derive([{"analysis_id": "ieu-a-1"}, {"analysis_id": "ieu-a-2"}],
                              [{"id": "ieu-a-1", "ncase": "10", "ncontrol": "30"},
                               {"id": "ieu-a-2", "ncase": "10", "ncontrol": "NA", "sample_size": "50"}])
        self.assertEqual([(row["study_design"], row["sample_size"], row["n_cases"]) for row in derived.rows],
                         [("case-control", "40", "10"), ("quantitative", "50", "")])

    def test_a_log_odds_study_without_counts_is_case_control_and_listed(self) -> None:
        """The screen tested it on log odds, so the tier that stores it must be case-control's."""
        derived = self.derive([{"analysis_id": "ieu-b-1", "unit": "log odds"}, {"analysis_id": "ieu-b-2"}],
                              [{"id": "ieu-b-1", "sample_size": "900"}, {"id": "ieu-b-2", "sample_size": "800"}])
        self.assertEqual([(row["study_design"], row["declared_effect_scale"], row["n_cases"], row["sample_size"])
                          for row in derived.rows],
                         [("case-control", "log_or", "", "900"), ("quantitative", "", "", "800")])
        self.assertEqual(derived.missing["case_control_counts"], ["ieu-b-1"])

    def test_the_unit_of_the_original_effects_is_the_sources_and_never_a_default(self) -> None:
        """ieu-b-38 is in mm Hg: its original effects are not SD, whatever is stored (#647 review).

        A unit the source does not give, or gives unreadably, is written as what is known, "not
        stated" -- never ``sd`` -- and still listed (#647 fix round 2)."""
        units = {"ieu-b-1": "mm Hg", "ieu-b-2": "SD (cm)", "ieu-b-3": "log odds", "ieu-b-4": "",
                 "ieu-b-5": "arbitrary score", "ieu-b-6": "years", "ieu-b-7": "beta_bolt",
                 "ieu-b-8": "standardised rank-transformed difference score", "ieu-b-9": "ratio"}
        derived = self.derive([{"analysis_id": a} for a in units], [{"id": a, "unit": u} for a, u in units.items()])
        self.assertEqual({row["source_analysis_id"]: row["original_effect_scale"] for row in derived.rows},
                         {"ieu-b-1": "mmHg", "ieu-b-2": "sd", "ieu-b-3": "log_or", "ieu-b-4": "not stated",
                          "ieu-b-5": "not stated", "ieu-b-6": "years", "ieu-b-7": "not stated",
                          "ieu-b-8": "standardised rank-transformed difference score", "ieu-b-9": "not stated"})
        self.assertEqual(derived.missing["original_effect_scale"], ["ieu-b-4", "ieu-b-5", "ieu-b-7", "ieu-b-9"])

    def test_only_a_targeted_array_or_a_marked_subset_is_left_not_imputed(self) -> None:
        """ADR 0046 §3: Metabochip and the splice list's marks; ieu-b-43's 'not imputed' genotypes are not (#647)."""
        from manifest_generation.providers.opengwas.legacy import not_imputed_table

        snapshot = self.snapshot(
            [{"analysis_id": "ieu-a-780"}, {"analysis_id": "ieu-b-114", "not_imputed": "yes"},
             {"analysis_id": "ieu-b-43"}, {"analysis_id": "ieu-a-1019"}],
            [{"id": "ieu-a-780", "note": "Metabo-chip"}, {"id": "ieu-b-114"},
             {"id": "ieu-b-43", "imputation_panel": "not imputed"}, {"id": "ieu-a-1019"}],
            triage=[{"id": "ieu-b-114", "reason": "sparse: 64,432 variants; name in --not-imputed"},
                    {"id": "ieu-a-1019", "reason": "sparse: 500,000 variants"}])
        table = not_imputed_table(snapshot)
        self.assertEqual(sorted(table), ["ieu-a-780", "ieu-b-114"])
        self.assertIn("targeted array", table["ieu-a-780"])

    def test_a_study_without_json_takes_the_catalogue_and_one_in_neither_is_named(self) -> None:
        derived = self.derive([{"analysis_id": "ieu-b-9"}], [],
                              triage=[{"id": "ieu-b-9", "population": "European", "author": "Doe J",
                                       "sample_size": "1000"}])
        self.assertEqual((derived.rows[0]["first_author"], derived.rows[0]["source_superpopulation"]),
                         ("Doe J", "EUR"))
        self.assertEqual(derived.from_catalogue, ["ieu-b-9"])
        with self.assertRaisesRegex(ValueError, "ieu-b-8: neither"):
            self.derive([{"analysis_id": "ieu-b-8"}], [])

    def test_a_study_the_splice_list_holds_or_leaves_out_is_no_row(self) -> None:
        derived = self.derive([{"analysis_id": "ieu-a-1", "status": "hold"}, {"analysis_id": "ieu-a-2"}],
                              [{"id": "ieu-a-1"}, {"id": "ieu-a-2"}])
        self.assertEqual([row["source_analysis_id"] for row in derived.rows], ["ieu-a-2"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
