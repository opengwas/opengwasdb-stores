#!/usr/bin/env python3
"""The BESD provider: chromosome file sets joined into one, and its ``.epi`` as a Source Metadata Table.

The file sets are written here by hand, independently of the writer, and the joined one
is read back with opengwasdb's own reader.

Run from the repository root:
    python3 tests/besd-provider/test_besd_provider.py
"""

from __future__ import annotations

import gzip
import hashlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import yaml
from opengwasdb.layouts.ragged.besd_reader import BESDReader, read_epi, read_esi

from manifest_generation.acquisition_manifest import load_acquisition_manifest, pass_lineage_path
from manifest_generation.providers.besd.acquire import AcquisitionError, acquire, chromosome_names, join
from manifest_generation.providers.besd.indel_references import (
    IndelReferenceError,
    Indel,
    Reading,
    Resources,
    decide,
    main,
    read_common_indels,
    read_contig,
    read_indels,
    settle_chromosome,
)
from manifest_generation.providers.besd.source_metadata_adapter import AdapterError, convert, intron_probe, read_introns, read_sample_sizes
from manifest_generation.source_metadata_table import load_source_metadata_table


def write(prefix: Path, chromosome: str, snps: list[str], probes: dict[str, list[tuple[int, float, float]]]) -> Path:
    """A SPARSE_FILE_TYPE_3 file set: magic, 15 words, val_num, offsets, row indices, values."""
    prefix.parent.mkdir(exist_ok=True)
    Path(f"{prefix}.esi").write_text("".join(
        f"{chromosome}\t{snp}\t0\t{1000 + n}\tA\tG\t0.2\n" for n, snp in enumerate(snps)))
    # No final newline, as some published files have.
    Path(f"{prefix}.epi").write_text("\n".join(
        f"{chromosome}\t{probe}\t0\t{500 + n}\tGENE{chromosome}{n}\t+" for n, probe in enumerate(probes)))
    offsets, rows, values = [0], [], []
    for found in probes.values():
        index = [row for row, _, _ in found]
        rows += index + index
        values += [beta for _, beta, _ in found] + [se for _, _, se in found]
        offsets += [offsets[-1] + len(found), offsets[-1] + 2 * len(found)]
    Path(f"{prefix}.besd").write_bytes(
        struct.pack("<16i", 3, 2865, len(snps), len(probes), *[-9] * 12) + struct.pack("<Q", len(values))
        + np.array(offsets, "<i8").tobytes() + np.array(rows, "<u4").tobytes()
        + np.array(values, "<f4").tobytes())
    return prefix


def sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class BesdProviderTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.parts = [
            write(self.tmp / "source" / "chr1", "1", ["rs1", "rs2", "rs3"], {
                "ENSG00000000001.5": [(0, 0.5, 0.1), (2, -0.3, 0.2)], "ENSG00000000002.1": [(1, 0.7, 0.15)]}),
            write(self.tmp / "source" / "chr2", "2", ["rs4", "rs5"], {"ENSG00000000003": [(1, 0.2, 0.3)]}),
        ]
        self.joined, self.manifest = self.tmp / "joined" / "full", self.tmp / "acquisition.tsv"

    def join(self) -> None:
        acquire(self.parts, self.joined, self.manifest, source_url="https://example.org/data")

    def test_each_probe_keeps_its_values_and_its_own_snps(self) -> None:
        self.join()
        snps, probes = read_esi(f"{self.joined}.esi"), read_epi(f"{self.joined}.epi")
        reader = BESDReader(f"{self.joined}.besd", len(probes))
        found = {}
        for probe in probes:
            index, betas, ses = reader.get_probe_associations(probe.row_idx)
            found[probe.probe_id] = [
                (snps[i].chromosome, snps[i].snp_id, round(float(b), 5), round(float(s), 5))
                for i, b, s in zip(index, betas, ses)
            ]
        self.assertEqual(found, {
            "ENSG00000000001.5": [("1", "rs1", 0.5, 0.1), ("1", "rs3", -0.3, 0.2)],
            "ENSG00000000002.1": [("1", "rs2", 0.7, 0.15)],
            "ENSG00000000003": [("2", "rs5", 0.2, 0.3)],
        })

    def test_each_row_names_the_file_its_probe_came_from(self) -> None:
        self.join()
        entries = load_acquisition_manifest(self.manifest).entries
        self.assertEqual(
            [(e.source_probe_id, e.lineage.original_location, e.lineage.original_sha256) for e in entries],
            [(probe, str(part), sha(f"{part}.besd")) for probe, part in (
                ("ENSG00000000001.5", self.parts[0]), ("ENSG00000000002.1", self.parts[0]),
                ("ENSG00000000003", self.parts[1]))])
        self.assertEqual({(e.location, e.sha256) for e in entries},
                         {(str(self.joined), sha(f"{self.joined}.besd"))})
        record = yaml.safe_load(pass_lineage_path(self.manifest).read_text())
        self.assertEqual(record["joined"]["counts"], {"probes": 3, "snps": 5, "associations": 4})
        self.assertEqual([o["counts"]["associations"] for o in record["joined_from"]], [3, 1])

    def test_a_source_that_cannot_be_joined_is_refused(self) -> None:
        besd = Path(f"{self.parts[1]}.besd")
        good = besd.read_bytes()
        for bad, said in (
            (struct.pack("<I", 5) + good[4:], "file type 5"), (good[:-4], "do not fill"),
            # Two betas and no SE.
            (good[:80] + struct.pack("<Q", 2) + good[88:], "unequal numbers"),
            # The one association's row index, past the .esi's two SNPs.
            (good[:-16] + struct.pack("<II", 2, 2) + good[-8:], "past its .esi"),
        ):
            besd.write_bytes(bad)
            with self.assertRaisesRegex(AcquisitionError, said):
                self.join()
            self.assertEqual(list(self.joined.parent.glob("*")), [])
        besd.write_bytes(good)
        with self.assertRaisesRegex(AcquisitionError, "more than one file: ENSG00000000003"):
            acquire([self.parts[1]] * 2, self.joined, self.manifest, source_url="")
        self.assertFalse(self.manifest.exists())

    def test_a_recorded_acquisition_is_not_rewritten(self) -> None:
        self.join()
        before = Path(f"{self.joined}.besd").read_bytes()
        with self.assertRaisesRegex(AcquisitionError, "is not rewritten"):
            self.join()
        self.assertEqual(Path(f"{self.joined}.besd").read_bytes(), before)

    def test_a_probe_without_associations_is_left_out_and_named(self) -> None:
        self.parts[0] = write(self.tmp / "source" / "chr1", "1", ["rs1", "rs2"], {
            "ENSG00000000001": [(0, 0.5, 0.1)], "ENSG00000000009.1": [], "ENSG00000000002": [(1, 0.7, 0.15)]})
        self.join()
        probes = read_epi(f"{self.joined}.epi")
        reader = BESDReader(f"{self.joined}.besd", len(probes))
        self.assertEqual(
            [(p.probe_id, [round(float(b), 5) for b in reader.get_probe_associations(p.row_idx)[1]]) for p in probes],
            [("ENSG00000000001", [0.5]), ("ENSG00000000002", [0.7]), ("ENSG00000000003", [0.2])])
        self.assertEqual(len(load_acquisition_manifest(self.manifest).entries), 3)
        record = yaml.safe_load(pass_lineage_path(self.manifest).read_text())
        self.assertEqual(record["probes_without_associations"], ["ENSG00000000009.1"])
        self.assertEqual(struct.unpack("<5i", Path(f"{self.joined}.besd").read_bytes()[:20]), (3, 2865, 4, 3, -9))

    def test_a_comment_line_moves_no_snp(self) -> None:
        esi = Path(f"{self.parts[0]}.esi")
        esi.write_text("# a comment\n" + esi.read_text())
        self.test_each_probe_keeps_its_values_and_its_own_snps()
        record = yaml.safe_load(pass_lineage_path(self.manifest).read_text())
        self.assertEqual([o["counts"]["snps"] for o in record["joined_from"]], [3, 2])

    def test_a_run_that_finds_another_writing_leaves_its_files(self) -> None:
        other = Path(f"{self.joined}.besd")

        def begun_by_another(parts, out_prefix) -> None:
            other.parent.mkdir()
            other.write_text("another run's")
            join(parts, out_prefix)

        with mock.patch("manifest_generation.providers.besd.acquire.join", begun_by_another):
            with self.assertRaises(FileExistsError):
                self.join()
        self.assertEqual(other.read_text(), "another run's")

    def test_two_runs_cannot_record_one_manifest(self) -> None:
        def second_run(parts, out_prefix) -> None:
            for name in (self.manifest, Path(f"{self.manifest}.gz")):
                with self.assertRaisesRegex(AcquisitionError, "another run is acquiring"):
                    acquire([], Path(f"{self.joined}-elsewhere"), name, source_url="u")
            join(parts, out_prefix)

        with mock.patch("manifest_generation.providers.besd.acquire.join", second_run):
            self.join()
        self.assertEqual([p.name for p in self.manifest.parent.glob(".*acquiring")], [])
        self.assertTrue(self.manifest.is_file())

    def test_chromosome_names(self) -> None:
        self.assertEqual(chromosome_names("1-3,X"), ["1", "2", "3", "X"])

    def convert(self, **changed) -> int:
        study = {"sample_size": 2443, "tissue": "brain_cortex", "first_author": "Qi", "publication_pmid": "35982161"}
        return convert(self.parts[0], self.tmp / "table.tsv", **{**study, **changed})

    def test_a_probe_keeps_its_version_as_the_analysis_and_not_as_the_target(self) -> None:
        self.assertEqual(self.convert(), 2)
        row = load_source_metadata_table(self.tmp / "table.tsv").rows[0]
        self.assertEqual(
            [row[c] for c in ("source_analysis_id", "source_probe_id", "target_ensembl_gene_id",
                              "source_trait_label", "sample_size", "target_chromosome", "target_start", "tissue")],
            ["ENSG00000000001.5", "ENSG00000000001.5", "ENSG00000000001", "GENE10", "2443", "1", "500",
             "brain_cortex"])

    def test_each_probe_takes_its_own_published_sample_size(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            prefix = write(directory / "in" / "x", "1", ["a"], {p: [(0, 1.0, 1.0)] for p in (
                "ENSG00000000001", "ENSG00000000002")})
            table, out = directory / "sizes.tsv", directory / "out.tsv"
            study = {"tissue": "liver", "first_author": "A", "publication_pmid": "1"}
            table.write_text("source_probe_id\tsample_size\nENSG00000000001\t145\n")
            with self.assertRaisesRegex(AdapterError, "ENSG00000000002 has no sample size"):
                convert(prefix, out, sample_size=read_sample_sizes(table), **study)
            table.write_text(table.read_text() + "ENSG00000000002\t1183\n")
            convert(prefix, out, sample_size=read_sample_sizes(table), **study)
            self.assertEqual([row["sample_size"] for row in load_source_metadata_table(out).rows], ["145", "1183"])
            table.write_text(table.read_text() + "ENSG00000000002\t9\n")
            with self.assertRaisesRegex(AdapterError, "twice"):
                read_sample_sizes(table)

    def test_an_intron_is_described_by_the_studys_table(self) -> None:
        one, two = "1:5:9:clu_1_+", "1:20:30:clu_2_-"
        self.assertEqual([intron_probe(name) for name in (one, two, "ENSG00000000001")],
                         ["1_5_9_clu_1_plus", "1_20_30_clu_2_minus", "ENSG00000000001"])
        epi, table = Path(f"{self.parts[0]}.epi"), self.tmp / "introns.tsv"
        epi.write_text(f"1\t{intron_probe(one)}\t0\t7\tA\tNA\n1\t{intron_probe(two)}\t0\t25\tA,B\tNA\n")
        lines = ["phenotype_id\tgene_id\tgene_name", f"{one}\tENSG00000000001\tA",
                 f"{two}\tENSG00000000001,ENSG00000000002\tA,B"]
        table.write_text("\n".join(lines) + "\n")
        self.assertEqual(self.convert(introns=read_introns(table)), 2)
        columns = ("source_probe_id", "target_assay_id", "source_trait_label", "target_ensembl_gene_id",
                   "target_start", "target_end")
        self.assertEqual(
            [[row[c] for c in columns] for row in load_source_metadata_table(self.tmp / "table.tsv").rows],
            [["1_5_9_clu_1_plus", one, "A intron 1:5-9", "ENSG00000000001", "5", "9"],
             ["1_20_30_clu_2_minus", two, "A,B intron 1:20-30", "", "20", "30"]])
        (self.tmp / "table.tsv").unlink()
        for name in ("1:9:5:clu_1_+", "2:5:9:clu_1_+", "ENSG00000000001", "1:5:9:clu_7_+"):
            epi.write_text(f"1\t{intron_probe(name)}\t0\t7\tA\tNA\n")
            known = {} if "clu_7" in name else {intron_probe(name): (name, "ENSG00000000001", "A")}
            with self.assertRaisesRegex(AdapterError, "is no intron of"):
                self.convert(introns=known)
        epi.write_text(f"1\t{intron_probe(one)}\t0\t10\tA\tNA\n")
        with self.assertRaisesRegex(AdapterError, "is no intron of"):  # its middle is past its end
            self.convert(introns=read_introns(table))
        for bad in (lines + [lines[1]], [lines[0], f"{one}\tENSG1\tA"], [lines[0], f"{one}\tENSG00000000001\tA,B"],
                    [lines[0], f"{one}\tENSG00000000001\t"], ["phenotype_id\tgene_id", f"{one}\tENSG00000000001"]):
            table.write_text("\n".join(bad) + "\n")
            with self.assertRaises(AdapterError):
                read_introns(table)

    def test_a_recorded_table_is_not_rewritten(self) -> None:
        self.convert()
        before = (self.tmp / "table.tsv").read_bytes()
        with self.assertRaisesRegex(AdapterError, "is not rewritten"):
            self.convert(publication_pmid="1")
        self.assertEqual((self.tmp / "table.tsv").read_bytes(), before)

    def test_an_epi_that_cannot_be_described_is_refused(self) -> None:
        good = "1\tENSG00000000001\t0\t5\tG\t+"
        for lines, said in (
            ("1\tintron_1\t0\t5\tG\t+", "is no Ensembl gene"), (f"{good}\n{good}", "line 2: probe .* repeated"),
            (good.replace("1\t", "chr1\t", 1), "not in the vocabulary"), (good.replace("\t5\t", "\t0\t"), "base pair"),
            (good + "\tx", "7 column"), ("", "no probes"),
        ):
            Path(f"{self.parts[0]}.epi").write_text(lines)
            with self.assertRaisesRegex(AdapterError, said):
                self.convert()
        with self.assertRaisesRegex(AdapterError, "tissue"):
            self.convert(tissue=" ")
        self.assertFalse((self.tmp / "table.tsv").exists())


class IndelReferenceTest(unittest.TestCase):
    """A deletion read both ways: ``DEL`` if a2 is the reference, ``INS`` if a1 is."""

    DEL, INS = Reading("CA", "C", "1:10:CA:C", 0.3), Reading("C", "CA", "1:10:C:CA", 0.7)

    def decided(self, common=(), panel=None, first=None, second=None):
        chosen, how = decide(first or self.DEL, second or self.INS, set(common), panel or {})
        return chosen and chosen.cpra, how

    def test_each_rule_and_each_reason(self) -> None:
        deletion, insertion = self.DEL.cpra, self.INS.cpra
        nowhere = Reading("C", "CA", "", 0.7)
        for evidence, said in (
            ({"common": [deletion]}, (deletion, "common_variant")),
            ({"common": [insertion]}, (insertion, "common_variant")),
            ({"panel": {insertion: 0.65}}, (insertion, "panel_frequency")),
            # Both known: the frequency decides.
            ({"common": [deletion, insertion], "panel": {deletion: 0.31}}, (deletion, "panel_frequency")),
            ({"common": [deletion], "panel": {insertion: 0.7}}, (None, "conflict")),
            ({"common": [deletion], "panel": {deletion: 0.55}}, (None, "frequency_disagrees")),
            ({"common": [deletion, insertion]}, (None, "undecided")),
            ({}, (None, "undecided")),
            # GRCh38 alone refuses one reading: not evidence (opengwasdb ADR 0108).
            ({"second": nowhere}, (None, "genome_only")),
        ):
            with self.subTest(evidence=evidence):
                self.assertEqual(self.decided(**evidence), said)

    def test_a_contig_is_read_whole_and_in_upper_case(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fasta = Path(directory) / "x.fa"
            fasta.write_bytes(b">1\nACGT\nac\n>2\nGGTT\nCCAA\n")
            Path(f"{fasta}.fai").write_text("1\t6\t3\t4\t5\n2\t8\t14\t4\t5\n")
            self.assertEqual([read_contig(fasta, c) for c in "12"], [b"ACGTAC", b"GGTTCCAA"])
            with self.assertRaisesRegex(IndelReferenceError, "no contig 3"):
                read_contig(fasta, "3")

    def test_only_indels_of_known_bases_with_a_frequency_are_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            esi = Path(directory) / "x.esi"
            rows = ["1 rs1 0 10 C CA 0.3", "1 rs2 0 11 A G 0.3", "1 rs3 0 12 * CA 0.3",
                    "1 rs4 0 13 C CA NA", "2 rs5 0 14 TTT CTT 0.3", "2 rs6 0 15 GA G 0.1"]
            esi.write_text("".join(row.replace(" ", "\t") + "\n" for row in rows))
            self.assertEqual({c: [i.snp_id for i in found] for c, found in read_indels(esi).items()},
                             {"1": ["rs1"], "2": ["rs6"]})
            esi.write_text("1\trs1\t0\t10\tC\tCA\n")
            with self.assertRaisesRegex(IndelReferenceError, "6 column"):
                read_indels(esi)

    def _settled(self, directory: Path, resources: Resources) -> tuple[list[str], list[str]]:
        """Settle one insertion whose C>CA reading the panel has at the source's frequency; the command run too."""
        tables = resources.panel / "1"
        tables.mkdir(parents=True)
        (tables / "b.tsv").write_text("1:10:C:CA\tx\t0.3\n")
        ran: list[list[str]] = []

        def to_cpra(command, **_):
            ran.append(command)
            rows = Path(command[2]).read_text().splitlines()[1:]
            cpras = [f"1:{pos}:{ref}:{alt}" for _chr, pos, alt, ref, _ref in (row.split("\t") for row in rows)]
            Path(command[command.index("--output") + 1]).write_text("\n".join(["grch38_cpra", *cpras]) + "\n")
            return mock.Mock(returncode=0)

        with mock.patch("manifest_generation.providers.besd.indel_references.subprocess.run", to_cpra):
            lines, _, _ = settle_chromosome([Indel("1", "rs1", 10, "CA", "C", 0.3)], frozenset(), resources)
        return lines, ran[0]

    def test_the_common_variants_are_read_once_and_by_chromosome(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "common.gz"
            path.write_bytes(gzip.compress(b"cpra\n1:10:C:CA\n1:11:C:T\n2:5:GA:G\n"))
            self.assertEqual(read_common_indels(path), {"1": {"1:10:C:CA"}, "2": {"2:5:GA:G"}})

    def test_a_grch38_source_is_not_lifted_and_needs_no_other_genome(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            common = directory / "common.gz"
            common.write_bytes(gzip.compress(b""))
            resources = Resources(None, directory / "genome", None, common, directory / "panel")
            lines, command = self._settled(directory, resources)
        self.assertEqual(lines, ["1\t10\tC\tCA\trs1\t1:10:C:CA\tpanel_frequency"])
        self.assertEqual(command[command.index("--assembly") + 1], "GRCh38")
        self.assertNotIn("--chain-file", command)

    def test_a_grch37_source_is_lifted_and_read_against_its_own_genome(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            common, fasta = directory / "common.gz", directory / "old.fa"
            common.write_bytes(gzip.compress(b""))
            fasta.write_text(">1\nAAAAAAAAAGAA\n")
            Path(f"{fasta}.fai").write_text("1\t12\t3\t12\t13\n")
            resources = Resources(fasta, directory / "genome", directory / "chain", common, directory / "panel")
            lines, command = self._settled(directory, resources)
        self.assertEqual(lines, [])
        self.assertEqual(command[command.index("--assembly") + 1], "GRCh37")
        self.assertIn("--chain-file", command)

    def test_the_lift_files_are_given_for_grch37_and_only_for_it(self) -> None:
        common = ["--prefix", "x", "--byte-genome", "g", "--common-variants", "c", "--panel", "p", "--out", "o"]
        lift = ["--source-fasta", "f", "--chain-file", "c"]
        for arguments in (common, [*common, *lift[:2]], [*common, "--source-build", "GRCh38", *lift]):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                main(arguments)


if __name__ == "__main__":
    unittest.main()
