#!/usr/bin/env python3
"""Tests for the maintained HapMap3 GRCh38 Reference Resource (#208, #607).

1. the declaration records provenance, reference assembly, variant identity
   convention, row count, source checksum, the CPRA list's checksum, the dbSNP
   table's and Byte Genome's identities, and every count by reason;
2. the maintained list is the derived 1,216,321-row CPRA list, identified by the
   declared byte checksum (verified in place when the reference root is present,
   skipped when it is not -- CI has no large data);
3. verification refuses a missing, malformed, duplicate, non-normal,
   wrong-length or checksum-mismatched list, and a source or reconciliation
   count that does not match the declaration;
4. the derivation (`build_hm3_cpra.derive`) carries an rsid across only to the
   one CPRA dbSNP gives it, and counts every other by reason.

The fixtures are tiny and hermetic; the only environment-dependent test is the
in-place check of the real list, which skips when the reference root is absent.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
RESOURCE_DIR = REPO_ROOT / "resources" / "reference-resources" / "hapmap3-hg38"
VERIFIER_DIR = REPO_ROOT / "tools" / "reference-resources" / "hapmap3-hg38"
if str(VERIFIER_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFIER_DIR))

import build_hm3_cpra as builder  # noqa: E402
import verify_hm3_resource as verifier  # noqa: E402

RESOURCE_YAML = RESOURCE_DIR / "resource.yaml"
PROVENANCE_JSON = RESOURCE_DIR / "provenance.json"

DERIVED_ROW_COUNT = 1216321
DERIVED_SHA256 = "16fea6269868f865ef6e610cde9cabdabdc2d8fc03aa354dde4df58b5c2eebba"
DERIVED_BYTES = 19038323
SOURCE_MD5 = "153ecc2bcfa740afafe656e6a384d769"
SOURCE_RSIDS = 1217311
MAINTAINED_LOCATION = "/data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.cpra.txt"

# REF second in sort order: a CPRA is REF first, not sorted, so a rule that
# sorted the allele pair (the 0.3.0 ALID rule) would refuse it.
REF_SECOND_CPRA = "1:817186:G:A"
LIST = "1:817186:G:A\n1:817341:A:G\n1:818802:C:T\n"


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def md5_bytes(raw: bytes) -> str:
    return hashlib.md5(raw).hexdigest()


def counts(**overrides) -> dict:
    document = {
        "source_rsids": 7,
        "named": 3,
        "absent_from_dbsnp": 1,
        "off_primary_contigs": 1,
        "several_cpras": 1,
        "allele_disagreement": 1,
    }
    document.update(overrides)
    return document


def write_yaml(directory: Path, cpra_path: Path, raw: bytes, **overrides) -> Path:
    document = {
        "resource_id": "hapmap3-hg38",
        "kind": "variant_list",
        "genome_build": "GRCh38",
        "location": str(cpra_path),
        "row_count": 3,
        "checksums": {
            "cpra_sha256": sha256_bytes(raw),
            "cpra_bytes": len(raw),
        },
        "source": {},
        "derivation": {"counts": counts()},
    }
    document.update(overrides)
    path = directory / "resource.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


class TestDeclarationIntegrity(unittest.TestCase):
    """Acceptance criterion 1: the declaration records what it must."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.document = yaml.safe_load(RESOURCE_YAML.read_text(encoding="utf-8"))

    def test_declares_provenance_and_identity(self) -> None:
        document = self.document
        self.assertEqual(document["resource_id"], "hapmap3-hg38")
        self.assertEqual(document["kind"], "variant_list")
        self.assertEqual(document["genome_build"], "GRCh38")
        self.assertEqual(document["location_kind"], "external_file")
        # Large data lives outside Git; never a repo-relative tracked file.
        self.assertEqual(document["location"], MAINTAINED_LOCATION)
        self.assertIn("chrom:pos:REF:ALT", document["variant_id_convention"])

    def test_records_row_count_and_checksums(self) -> None:
        document = self.document
        self.assertEqual(document["row_count"], DERIVED_ROW_COUNT)
        checksums = document["checksums"]
        self.assertEqual(checksums["cpra_sha256"], DERIVED_SHA256)
        self.assertEqual(checksums["source_md5"], SOURCE_MD5)
        self.assertEqual(len(checksums["source_sha256"]), 64)
        self.assertEqual(checksums["cpra_bytes"], DERIVED_BYTES)

    def test_source_is_the_publisher_verified_ldsc_list(self) -> None:
        source = self.document["source"]
        self.assertEqual(source["file"], "w_hm3.snplist.gz")
        self.assertIn("zenodo.org", source["url"])
        self.assertEqual(source["columns"], ["SNP", "A1", "A2"])

    def test_every_reason_is_counted_and_the_counts_balance(self) -> None:
        derivation = verifier.verify_reconciliation(self.document, row_count=DERIVED_ROW_COUNT)
        recorded = derivation["counts"]
        self.assertEqual(set(recorded), {"source_rsids", "named", *verifier.DROP_REASONS})
        self.assertEqual(verifier.DROP_REASONS, builder.DROP_REASONS)
        self.assertEqual(recorded["source_rsids"], SOURCE_RSIDS)
        self.assertEqual(
            recorded["named"] + sum(recorded[reason] for reason in verifier.DROP_REASONS),
            SOURCE_RSIDS,
        )

    def test_derivation_names_its_inputs(self) -> None:
        derivation = self.document["derivation"]
        self.assertEqual(derivation["script"], "tools/reference-resources/hapmap3-hg38/build_hm3_cpra.py")
        self.assertTrue((REPO_ROOT / derivation["script"]).is_file())
        self.assertEqual(derivation["dbsnp_table"]["dbsnp_build"], "157")
        self.assertTrue(derivation["dbsnp_table"]["path"].endswith("cpra-rsids-v4b"))
        self.assertEqual(len(derivation["dbsnp_table"]["provenance_sha256"]), 64)
        self.assertEqual(derivation["byte_genome"]["assembly"], "GRCh38")
        self.assertEqual(len(derivation["byte_genome"]["sequence_digest"]), 64)

    def test_provenance_json_is_the_derivation_report(self) -> None:
        provenance = json.loads(PROVENANCE_JSON.read_text(encoding="utf-8"))
        derivation = self.document["derivation"]
        self.assertEqual(provenance["output"]["path"], self.document["location"])
        self.assertEqual(provenance["output"]["sha256"], self.document["checksums"]["cpra_sha256"])
        self.assertEqual(provenance["output"]["rows"], self.document["row_count"])
        self.assertEqual(provenance["inputs"]["source"]["md5"], self.document["checksums"]["source_md5"])
        self.assertEqual(provenance["inputs"]["dbsnp_table"], derivation["dbsnp_table"])
        self.assertEqual(provenance["inputs"]["byte_genome"], derivation["byte_genome"])
        self.assertEqual(provenance["counts"], {**derivation["counts"], **derivation["subcounts"]})
        for reason in verifier.DROP_REASONS:
            self.assertEqual(len(provenance["dropped"][reason]), derivation["counts"][reason])


class TestNormalCpraRule(unittest.TestCase):
    """The verifier reads the CPRA rule the engine applies to a 0.4.0 variant list."""

    def test_accepts_normal_cpras(self) -> None:
        for cpra in ("1:817186:A:G", REF_SECOND_CPRA, "22:1:C:T", "X:100:A:C", "MT:1:A:G", "1:5:AT:A"):
            with self.subTest(cpra=cpra):
                self.assertEqual(verifier.normal_cpra_or_none(cpra), cpra)

    def test_refuses_what_is_not_a_normal_cpra(self) -> None:
        for cpra in (
            "chr1:817186:A:G",       # chr prefix: parse_cpra normalises it, the list may not
            "1:817186:a:g",          # lower-case alleles
            "1:0:A:G",               # non-positive position
            "1:817186:A:A",          # identical alleles
            "1:5:AT:AC",             # trimmable pair: not normal
            "7_KI270803v1_alt:1:A:G",  # off the primary contigs
            "1:817186:A",            # too few fields
            "1:817186:A:N",          # non-ACGT allele
            "not-a-cpra",
        ):
            with self.subTest(cpra=cpra):
                self.assertIsNone(verifier.normal_cpra_or_none(cpra))

    def test_agrees_with_the_engine_variant_list_reader(self) -> None:
        from opengwasdb.layouts.dense.indexed_subsets import read_variant_list

        candidates = [REF_SECOND_CPRA, "1:2:C:T", "1:5:AT:AC", "7_KI270803v1_alt:1:A:G", "not-a-cpra"]
        with tempfile.TemporaryDirectory() as tmp:
            for candidate in candidates:
                path = Path(tmp) / "list.txt"
                path.write_text(candidate + "\n", encoding="utf-8")
                try:
                    consumer = read_variant_list(path, format_version="0.4.0").alids[0]
                except Exception:  # noqa: BLE001 - the consumer's rejection type
                    consumer = None
                with self.subTest(candidate=candidate):
                    self.assertEqual(consumer, verifier.normal_cpra_or_none(candidate))


class TestCpraFileVerification(unittest.TestCase):
    """Acceptance criterion 3: every refusal class is loud and named."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm3_resource_")
        self.tmp = Path(self._tmp.name)
        self.cpra_path = self.tmp / "hm3.grch38.cpra.txt"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, text: str) -> bytes:
        raw = text.encode("utf-8")
        self.cpra_path.write_bytes(raw)
        return raw

    def verify(self, raw: bytes, **overrides):
        return verifier.verify_cpra_file(
            self.cpra_path,
            expected_sha256=overrides.pop("sha256", sha256_bytes(raw)),
            expected_bytes=overrides.pop("bytes", len(raw)),
            expected_rows=overrides.pop("rows", 3),
        )

    def test_accepts_a_normal_cpra_list(self) -> None:
        raw = self.write(LIST)
        self.assertEqual(self.verify(raw), 3)

    def test_missing_file_is_refused(self) -> None:
        with self.assertRaises(verifier.VerificationError) as ctx:
            verifier.verify_cpra_file(
                self.tmp / "absent.txt", expected_sha256=None, expected_bytes=None, expected_rows=None
            )
        self.assertIn("not found", str(ctx.exception))

    def test_malformed_line_is_refused_with_its_number(self) -> None:
        raw = self.write("1:817186:G:A\nnot-a-cpra\n1:817341:A:G\n")
        with self.assertRaises(verifier.VerificationError) as ctx:
            self.verify(raw)
        self.assertIn(":2:", str(ctx.exception))
        self.assertIn("not a normal CPRA", str(ctx.exception))

    def test_duplicate_is_refused(self) -> None:
        raw = self.write("1:817186:G:A\n1:817186:G:A\n1:817341:A:G\n")
        with self.assertRaises(verifier.VerificationError) as ctx:
            self.verify(raw)
        self.assertIn("duplicate CPRA", str(ctx.exception))

    def test_non_normal_line_is_refused(self) -> None:
        raw = self.write("1:817186:G:A\nchr1:817341:A:G\n1:818802:C:T\n")
        with self.assertRaises(verifier.VerificationError) as ctx:
            self.verify(raw)
        self.assertIn("not a normal CPRA", str(ctx.exception))

    def test_checksum_mismatch_is_refused(self) -> None:
        raw = self.write(LIST)
        with self.assertRaises(verifier.VerificationError) as ctx:
            self.verify(raw, sha256="0" * 64)
        self.assertIn("SHA-256 mismatch", str(ctx.exception))

    def test_byte_count_mismatch_is_refused(self) -> None:
        raw = self.write(LIST)
        with self.assertRaises(verifier.VerificationError) as ctx:
            self.verify(raw, bytes=len(raw) + 1)
        self.assertIn("byte size mismatch", str(ctx.exception))

    def test_row_count_mismatch_is_refused(self) -> None:
        raw = self.write(LIST)
        with self.assertRaises(verifier.VerificationError) as ctx:
            self.verify(raw, rows=2)
        self.assertIn("row count mismatch", str(ctx.exception))

    def test_invalid_utf8_is_refused(self) -> None:
        (self.cpra_path).write_bytes(b"1:817186:G:A\n\xff\xfe\n")
        with self.assertRaises(verifier.VerificationError) as ctx:
            verifier.verify_cpra_file(
                self.cpra_path, expected_sha256=None, expected_bytes=None, expected_rows=None
            )
        self.assertIn("UTF-8", str(ctx.exception))


class TestSourceAndReconciliation(unittest.TestCase):
    """The declared source checksum and the rsID balance are gated too."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm3_source_")
        self.tmp = Path(self._tmp.name)
        self.source_path = self.tmp / "w_hm3.snplist.gz"
        with gzip.open(self.source_path, "wt", encoding="utf-8") as handle:
            handle.write("SNP\tA1\tA2\nrs1\tG\tA\nrs2\tA\tG\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_source_checksums_and_row_count(self) -> None:
        raw = self.source_path.read_bytes()
        rows = verifier.verify_source(
            self.source_path,
            expected_md5=md5_bytes(raw),
            expected_sha256=sha256_bytes(raw),
            expected_bytes=len(raw),
            expected_rsid_rows=2,
        )
        self.assertEqual(rows, 2)

    def test_source_md5_mismatch_is_refused(self) -> None:
        with self.assertRaises(verifier.VerificationError) as ctx:
            verifier.verify_source(
                self.source_path,
                expected_md5="0" * 32,
                expected_sha256=None,
                expected_bytes=None,
                expected_rsid_rows=None,
            )
        self.assertIn("MD5 mismatch", str(ctx.exception))

    def test_source_rsid_count_mismatch_is_refused(self) -> None:
        with self.assertRaises(verifier.VerificationError) as ctx:
            verifier.verify_source(
                self.source_path,
                expected_md5=None,
                expected_sha256=None,
                expected_bytes=None,
                expected_rsid_rows=99,
            )
        self.assertIn("rsID row count mismatch", str(ctx.exception))

    def test_source_header_is_checked(self) -> None:
        (self.tmp / "bad.gz").write_bytes(gzip.compress(b"not a header\nrs1\tG\tA\n"))
        with self.assertRaises(verifier.VerificationError) as ctx:
            verifier.verify_source(
                self.tmp / "bad.gz",
                expected_md5=None,
                expected_sha256=None,
                expected_bytes=None,
                expected_rsid_rows=None,
            )
        self.assertIn("header", str(ctx.exception))

    def test_unbalanced_reconciliation_is_refused(self) -> None:
        document = {"derivation": {"counts": counts(source_rsids=10)}}
        with self.assertRaises(verifier.VerificationError) as ctx:
            verifier.verify_reconciliation(document, row_count=3)
        self.assertIn("does not balance", str(ctx.exception))

    def test_a_missing_reason_is_refused(self) -> None:
        recorded = counts()
        del recorded["off_primary_contigs"]
        with self.assertRaises(verifier.VerificationError) as ctx:
            verifier.verify_reconciliation({"derivation": {"counts": recorded}}, row_count=3)
        self.assertIn("off_primary_contigs", str(ctx.exception))

    def test_named_row_count_mismatch_is_refused(self) -> None:
        document = {"derivation": {"counts": counts()}}
        with self.assertRaises(verifier.VerificationError) as ctx:
            verifier.verify_reconciliation(document, row_count=4)
        self.assertIn("rows", str(ctx.exception))


class FakeGenome:
    """A Byte Genome of one short contig per label, read as `to_cpra` reads it."""

    def __init__(self, contigs: dict[str, str]) -> None:
        self.contigs = contigs

    def fetch(self, chrom: str, start: int, end: int) -> str:
        return self.contigs[chrom][start:end]

    def digest(self) -> str:
        return "fixture"


class FakeLookup:
    def __init__(self, rsids: list[int]) -> None:
        self.rsid = rsids
        self.named = [rsid != 0 for rsid in rsids]


class FakeTable:
    """The `DbsnpRsids` calls the derivation makes, over a CPRA -> rsid mapping."""

    def __init__(self, names: dict[str, int], merged: dict[int, int] | None = None,
                 listed: dict[str, frozenset[int]] | None = None) -> None:
        self.names = names
        self.merged = merged or {}
        self.listed = listed or {}

    def merged_into(self, rsids):
        return {rsid: self.merged[rsid] for rsid in rsids if rsid in self.merged}

    def placements(self, rsids):
        ranks = {str(n): n for n in range(1, 23)}
        found = {rsid: set() for rsid in rsids}
        for cpra, rsid in self.names.items():
            chrom, pos, _, _ = cpra.split(":")
            for named in {rsid, *self.listed.get(cpra, ())}:
                if named in found:
                    found[named].add((ranks[chrom], int(pos)))
        return {rsid: frozenset(places) for rsid, places in found.items()}

    def lookup(self, cpras):
        return FakeLookup([self.names.get(cpra, 0) for cpra in cpras])

    def listed_at(self, cpra):
        return self.listed.get(cpra, frozenset())


class TestCpraDerivation(unittest.TestCase):
    """build_hm3_cpra carries an rsid across only to the one CPRA dbSNP gives it."""

    #: chromosome 1 is ACGTACGTAC...; chromosome 2 is all G.
    GENOME = FakeGenome({"1": "ACGT" * 25, "2": "G" * 100})

    def derive(self, rows, table, off_primary=None):
        return builder.derive(
            [builder.SourceRow(rsid, a1, a2) for rsid, a1, a2 in rows], table, self.GENOME, off_primary
        )

    def test_each_reason_is_counted_and_the_balance_holds(self) -> None:
        table = FakeTable(
            {
                "1:2:C:T": 1,      # named; HapMap3 gives T/C, so A1 is ALT
                "1:3:G:A": 2,      # dbSNP's ALT is A, HapMap3 says G/T: disagreement
                "1:6:C:G": 3,      # rs3 at two sites, both allele-compatible
                "2:6:G:C": 3,
                "1:9:A:G": 40,     # rs4 was merged into rs40
                "1:4:T:C": 5,      # neither HapMap3 allele (A/G) is the genome's T
            },
            merged={4: 40},
        )
        result = self.derive(
            [(1, "T", "C"), (2, "G", "T"), (3, "C", "G"), (4, "A", "G"), (5, "A", "G"),
             (6, "A", "G"), (7, "A", "G")],
            table,
            off_primary=lambda unplaced: frozenset({7} & unplaced),
        )
        self.assertEqual(result.cpras, ["1:2:C:T", "1:9:A:G"])
        counts = result.counts
        self.assertEqual(counts["source_rsids"], 7)
        self.assertEqual(counts["named"], 2)
        self.assertEqual(counts["absent_from_dbsnp"], 1)
        self.assertEqual(counts["off_primary_contigs"], 1)
        self.assertEqual(counts["several_cpras"], 1)
        self.assertEqual(counts["allele_disagreement"], 2)
        self.assertEqual(counts["allele_disagreement.cpra_not_named_by_rsid"], 1)
        self.assertEqual(counts["allele_disagreement.allele_not_reference"], 1)
        self.assertEqual(counts["named_via_merge"], 1)
        self.assertEqual(counts["placed_at_several_sites"], 1)
        self.assertEqual(counts["named_at_disputed_cpra"], 0)
        self.assertEqual(
            counts["named"] + sum(counts[reason] for reason in builder.DROP_REASONS),
            counts["source_rsids"],
        )

    def test_an_rsid_dropped_at_a_disputed_cpra_is_still_named_there(self) -> None:
        table = FakeTable({"1:2:C:T": 1}, listed={"1:2:C:T": frozenset({1, 9})})
        result = self.derive([(9, "C", "T")], table)
        self.assertEqual(result.cpras, ["1:2:C:T"])
        self.assertEqual(result.counts["named_at_disputed_cpra"], 1)

    def test_two_rsids_becoming_one_cpra_are_refused(self) -> None:
        table = FakeTable({"1:2:C:T": 1, "1:6:C:T": 2}, merged={3: 1})
        with self.assertRaises(builder.DerivationError):
            self.derive([(1, "C", "T"), (3, "C", "T")], table)

    def test_output_is_in_variant_table_order_and_normal(self) -> None:
        table = FakeTable({"2:10:G:A": 1, "1:10:C:A": 2, "1:2:C:A": 3})
        result = self.derive([(1, "A", "G"), (2, "A", "C"), (3, "A", "C")], table)
        self.assertEqual(result.cpras, ["1:2:C:A", "1:10:C:A", "2:10:G:A"])
        for cpra in result.cpras:
            self.assertEqual(verifier.normal_cpra_or_none(cpra), cpra)


class TestCommandLine(unittest.TestCase):
    """`main` exits 0 on a matching fixture and 2 on every refusal."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm3_cli_")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_matching_fixture_exits_zero(self) -> None:
        cpra_path = self.tmp / "hm3.grch38.cpra.txt"
        raw = LIST.encode()
        cpra_path.write_bytes(raw)
        resource = write_yaml(self.tmp, cpra_path, raw)
        self.assertEqual(verifier.main(["--resource", str(resource), "--quiet"]), 0)

    def test_checksum_mismatch_exits_two(self) -> None:
        cpra_path = self.tmp / "hm3.grch38.cpra.txt"
        raw = LIST.encode()
        cpra_path.write_bytes(raw)
        resource = write_yaml(
            self.tmp, cpra_path, raw, checksums={"cpra_sha256": "0" * 64, "cpra_bytes": len(raw)}
        )
        self.assertEqual(verifier.main(["--resource", str(resource), "--quiet"]), 2)

    def test_missing_declaration_exits_two(self) -> None:
        self.assertEqual(verifier.main(["--resource", str(self.tmp / "nope.yaml"), "--quiet"]), 2)


class TestMaintainedResourceInPlace(unittest.TestCase):
    """Acceptance criterion 2, on hosts that hold the reference root."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.document = yaml.safe_load(RESOURCE_YAML.read_text(encoding="utf-8"))
        cls.cpra_path = Path(cls.document["location"])

    @unittest.skipUnless(
        Path(MAINTAINED_LOCATION).is_file(),
        "reference root not present (CI has no large data)",
    )
    def test_maintained_list_matches_the_derived_bytes(self) -> None:
        rows = verifier.verify_cpra_file(
            self.cpra_path,
            expected_sha256=DERIVED_SHA256,
            expected_bytes=DERIVED_BYTES,
            expected_rows=DERIVED_ROW_COUNT,
        )
        self.assertEqual(rows, DERIVED_ROW_COUNT)
        verifier.verify_reconciliation(self.document, row_count=rows)


def main() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("hapmap3-resource tests passed")


if __name__ == "__main__":
    main()
