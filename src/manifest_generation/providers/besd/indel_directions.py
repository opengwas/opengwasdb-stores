#!/usr/bin/env python3
"""Check which allele of each indel a study's own tables declare as the reference, and write the table a build reads.

A study whose genotypes were imputed on GRCh37 and lifted names GRCh37's reference allele.
Where the two genomes differ there, GRCh38's may be the other allele, and for an indel in a
repeat both alleles fit the sequence, so the build's own check cannot tell. Two things can:

1. the evidence of ``indel_references``: which reading is a known variant of the population
   the study sampled, at the study's frequency;
2. dbSNP: which reading has the rsid the study gives the variant, or one it was merged into.

Where either settles an indel, that is its reference allele. Where they disagree the indel is
left out, and so dropped by the build. Where ``indel_references`` found evidence for both
readings (``conflict``) dbSNP decides, and the indel is left out if it cannot; where it found the
frequency too far from the population's, or a reference allele the source's genome does not have,
the indel is left out. Where nothing is said either way the study's declaration stands.

``--declared`` has ``chromosome``, ``position``, ``ref``, ``alt`` and ``study_id`` (as
``interval_values`` writes it). ``<evidence>.unsettled.tsv.gz`` is read with ``--evidence``. The table written has the first four, which ``opengwasdb
build-ragged-besd --indel-references`` reads, and ``decided_by``. ``<out>.provenance.yaml``
records the inputs and how many indels each rule settled and turned. Nothing is overwritten.

Usage:
    python3 -m manifest_generation.providers.besd.indel_directions \\
        --declared <set>.indel-declared.tsv.gz --evidence <indel_references table> \\
        --dbsnp /data/opengwasdb/reference/dbsnp/157/derived/cpra-rsids-v4b \\
        --out <set>.indel-references.tsv.gz
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd
import yaml

from manifest_generation.providers.besd.indel_references import UNSETTLED_SUFFIX
from manifest_generation.providers.besd.interval_values import write_gzip
from manifest_generation.source_inventory import InventoryError, atomic_write, sha256_file

COLUMNS = ["chromosome", "position", "ref", "alt"]
#: Why ``indel_references`` left an indel unsettled, where that leaves the study's declaration standing.
SILENT = {"undecided", "genome_only"}


class IndelDirectionError(InventoryError):
    """The table cannot be written from these inputs."""


def _keyed(path: Path, columns: Sequence[str], names: dict[str, str] | None = None) -> pd.DataFrame:
    """The table at ``path``, by place and unordered alleles, each there once."""
    table = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False).rename(columns=names or {})
    if not set(columns) <= set(table):
        raise IndelDirectionError(f"{path} has not the columns {', '.join(columns)}")
    first = table["ref"] < table["alt"]
    low, high = table["ref"].where(first, table["alt"]), table["alt"].where(first, table["ref"])
    table.index = pd.Index(table["chromosome"] + ":" + table["position"] + ":" + low + ":" + high)
    if table.index.has_duplicates:
        raise IndelDirectionError(f"{path} has an indel twice: {table.index[table.index.duplicated()][0]}")
    return table


def by_rsid(declared: pd.DataFrame, rsids: Any) -> tuple[np.ndarray, np.ndarray]:
    """Whether dbSNP gives each row's ``study_id`` to the declared reading, and to the reverse."""
    number = declared["study_id"].str.extract(r"\Ars([1-9]\d{0,8})\Z")[0].fillna("0").astype("i8")
    merged = rsids.merged_into(number[number > 0].unique().tolist())
    current = number.map(lambda rsid: merged.get(rsid, rsid)).to_numpy()
    place = declared["chromosome"] + ":" + declared["position"] + ":"
    found = [
        rsids.lookup((place + ref + ":" + alt).tolist()).rsid.astype("i8")
        for ref, alt in ((declared["ref"], declared["alt"]), (declared["alt"], declared["ref"]))
    ]
    return tuple((rsid == current) & (current > 0) for rsid in found)


def decide(declared: pd.DataFrame, evidence: pd.DataFrame, unsettled: pd.DataFrame, rsids: Any) -> pd.DataFrame:
    """``declared`` with ``decided_by`` and ``turned``, its alleles in the direction decided."""
    known = evidence["ref"].reindex(declared.index)
    stands, turns = by_rsid(declared, rsids)
    # 1: as declared, -1: the other way round, 0: not settled.
    population = np.where(known.isna(), 0, np.where(known == declared["ref"], 1, -1))
    dbsnp = stands.astype("i8") - turns.astype("i8")
    way = np.where(population != 0, population, dbsnp)
    reason = unsettled["reason"].reindex(declared.index)
    torn = (reason == "conflict").to_numpy()
    against = (reason.notna() & ~reason.isin(SILENT)).to_numpy() & ~torn
    conflict = (population * dbsnp == -1) | (torn & (dbsnp == 0)) | against
    turned = (way == -1) & ~conflict
    return declared.assign(
        ref=declared["ref"].where(~turned, declared["alt"]), alt=declared["alt"].where(~turned, declared["ref"]), turned=turned,
        decided_by=np.select([conflict, population != 0, dbsnp != 0], ["conflict", "population", "dbsnp_rsid"], "study"),
    )


def write(declared: Path, evidence: Path, dbsnp: Path, out: Path) -> dict[str, Any]:
    """Write the table ``out`` and its provenance, and return the counts."""
    from opengwasdb.variants.dbsnp import DbsnpRsids

    record = Path(f"{out}.provenance.yaml")
    for path in (out, record):
        if path.exists():
            raise IndelDirectionError(f"{path} exists: recorded inputs are not rewritten")
    rest = Path(f"{evidence}{UNSETTLED_SUFFIX}")
    ours, theirs = _keyed(declared, [*COLUMNS, "study_id"]), _keyed(evidence, COLUMNS)
    unsettled = _keyed(rest, ["chromosome", "position", "ref", "alt", "reason"], {"a1": "ref", "a2": "alt"})
    if set(theirs.index) & set(unsettled.index) or set(theirs.index) | set(unsettled.index) != set(ours.index):
        raise IndelDirectionError(f"{evidence} and {rest} have not the indels of {declared}: they are of different file sets")
    table = decide(ours, theirs, unsettled, DbsnpRsids(dbsnp))
    kept = table[table["decided_by"] != "conflict"]
    counts = {
        "declared": len(table), "named": len(kept), "left_out_as_conflicting": len(table) - len(kept),
        "decided_by": {str(rule): int(n) for rule, n in kept["decided_by"].value_counts().items()},
        "turned": {str(rule): int(n) for rule, n in kept.loc[kept["turned"], "decided_by"].value_counts().items()},
    }
    try:
        write_gzip(out, kept[[*COLUMNS, "decided_by"]])
        atomic_write(record, yaml.safe_dump({
            "written_by": f"manifest_generation.providers.besd.indel_directions sha256:{sha256_file(Path(__file__))}",
            "declared": {"path": str(declared), "sha256": sha256_file(declared)},
            "evidence": {"path": str(evidence), "sha256": sha256_file(evidence)},
            "unsettled": {"path": str(rest), "sha256": sha256_file(rest)},
            "dbsnp": {"path": str(dbsnp), "provenance_sha256": sha256_file(dbsnp / "provenance.json")},
            "table": {"path": str(out), "sha256": sha256_file(out)}, "counts": counts,
        }, sort_keys=False, width=100))
    except BaseException:
        out.unlink(missing_ok=True)  # it was not here when the run began
        raise
    return counts


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--declared", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--dbsnp", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        counts = write(args.declared, args.evidence, args.dbsnp, args.out)
    except (InventoryError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"{args.out}: {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
