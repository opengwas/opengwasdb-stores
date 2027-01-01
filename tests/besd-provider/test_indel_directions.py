#!/usr/bin/env python3
"""Which allele of a study's indels is GRCh38's reference (``providers.besd.indel_directions``)."""

from __future__ import annotations

import gzip
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import yaml

from manifest_generation.providers.besd.indel_directions import IndelDirectionError, write


class Rsids:
    """dbSNP, as ``opengwasdb.variants.dbsnp.DbsnpRsids`` answers."""

    NAMES = {"1:10:AC:A": 1, "1:20:A:AC": 2, "1:30:A:AC": 30, "1:40:AC:A": 4, "1:60:A:AC": 6}

    def __init__(self, path: Path) -> None:
        pass

    def lookup(self, cpras):
        return types.SimpleNamespace(rsid=np.array([self.NAMES.get(cpra, 0) for cpra in cpras], "u4"))

    def merged_into(self, rsids):
        return {3: 30} if 3 in rsids else {}


class IndelDirections(unittest.TestCase):
    def setUp(self) -> None:
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name)
        (self.root / "provenance.json").write_text("{}")
        patch = mock.patch("opengwasdb.variants.dbsnp.DbsnpRsids", Rsids)
        patch.start()
        self.addCleanup(patch.stop)

    def run_it(self, declared, evidence, unsettled=None):
        if unsettled is None:  # what the evidence does not name, it is undecided about
            unsettled = [[*r[:2], r[3], r[2], "undecided"] for r in declared if r[:2] not in [e[:2] for e in evidence]]
        for name, header, rows in (("declared", "study_id", declared), ("evidence", "decided_by", evidence),
                                   ("evidence.gz.unsettled.tsv", "reason", unsettled)):
            alleles = ["a1", "a2"] if header == "reason" else ["ref", "alt"]
            with gzip.open(self.root / f"{name}.gz", "wt") as out:
                out.write("\t".join(["chromosome", "position", *alleles, header]) + "\n" + "".join("\t".join(r) + "\n" for r in rows))
        out = self.root / "out.tsv.gz"
        counts = write(self.root / "declared.gz", self.root / "evidence.gz", self.root, out)
        with gzip.open(out, "rt") as lines:
            return counts, [line.rstrip("\n").split("\t") for line in lines][1:]

    def test_each_rule(self) -> None:
        counts, rows = self.run_it(
            [["1", "10", "AC", "A", "rs1"], ["1", "20", "AC", "A", "rs2"], ["1", "30", "AC", "A", "rs3"], ["1", "40", "AC", "A", "rs4"],
             ["1", "50", "AC", "A", "rs5"], ["1", "60", "AC", "A", "."], ["1", "70", "AC", "A", "rs7"]],
            [["1", "10", "AC", "A", "x"], ["1", "40", "A", "AC", "x"], ["1", "50", "A", "AC", "x"]])
        self.assertEqual(rows, [
            ["1", "10", "AC", "A", "population"],
            ["1", "20", "A", "AC", "dbsnp_rsid"],  # dbSNP gives rs2 to the other reading
            ["1", "30", "A", "AC", "dbsnp_rsid"],  # and rs3 was merged into the one it gives there
            # 40: the population's reading is not dbSNP's
            ["1", "50", "A", "AC", "population"],
            ["1", "60", "AC", "A", "study"],       # no rsid to ask about
            ["1", "70", "AC", "A", "study"]])
        self.assertEqual(counts, {"declared": 7, "named": 6, "left_out_as_conflicting": 1,
                                  "decided_by": {"population": 2, "dbsnp_rsid": 2, "study": 2},
                                  "turned": {"dbsnp_rsid": 2, "population": 1}})
        record = yaml.safe_load((self.root / "out.tsv.gz.provenance.yaml").read_text())
        self.assertEqual(record["counts"], counts)
        with self.assertRaisesRegex(IndelDirectionError, "not rewritten"):
            self.run_it([], [])

    def test_evidence_that_was_rejected_is_not_silence(self) -> None:
        places = [("10", "rs1"), ("20", "rs2"), ("50", "rs5"), ("60", "rs6"), ("70", "rs7")]
        counts, rows = self.run_it([["1", place, "AC", "A", rsid] for place, rsid in places], [], [
            ["1", "10", "AC", "A", "conflict"], ["1", "20", "A", "AC", "conflict"], ["1", "50", "AC", "A", "conflict"],
            ["1", "60", "AC", "A", "frequency_disagrees"], ["1", "70", "AC", "A", "genome_only"]])
        self.assertEqual(rows, [
            ["1", "10", "AC", "A", "dbsnp_rsid"],
            ["1", "20", "A", "AC", "dbsnp_rsid"],
            # 50: dbSNP cannot settle it. 60: it may not.
            ["1", "70", "AC", "A", "study"]])
        self.assertEqual(counts["left_out_as_conflicting"], 2)

    def test_tables_that_do_not_belong_together_are_refused(self) -> None:
        good = ["1", "10", "AC", "A", "rs1"]
        for declared, evidence, message in (
            ([good, ["1", "10", "A", "AC", "rs1"]], [], "an indel twice"),
            ([good], [["1", "11", "AC", "A", "x"]], "different file sets"),
        ):
            with self.assertRaisesRegex(IndelDirectionError, message):
                self.run_it(declared, evidence)
            self.assertFalse((self.root / "out.tsv.gz").exists())
        with self.assertRaisesRegex(IndelDirectionError, "different file sets"):  # one that neither table has
            self.run_it([good], [], [])


if __name__ == "__main__":
    unittest.main()
