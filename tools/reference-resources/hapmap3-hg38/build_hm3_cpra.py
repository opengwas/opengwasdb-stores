#!/usr/bin/env python3
"""Derive the HapMap3 GRCh38 CPRA list from the LDSC rsid list (stores #607).

A 0.4.0 Store's variant list is normalised ``chrom:pos:REF:ALT`` CPRAs, the keys
`opengwasdb build-indexed-subset` reads for a CPRA Store. This tool turns the
LDSC HapMap3 rsid list (``w_hm3.snplist.gz``, columns ``SNP A1 A2``) into one,
through the dbSNP 157 CPRA -> rsid table and the GRCh38 Byte Genome every 0.4.0
build pins:

    pixi run python tools/reference-resources/hapmap3-hg38/build_hm3_cpra.py \\
        --output /data/opengwasdb/reference/hapmap3-hg38/hm3.grch38.cpra.txt \\
        --counts hm3.grch38.cpra.counts.json

For each rsid (followed through dbSNP's merges to the current one):

1. dbSNP's placements of the rsid on the 25 primary contigs (`DbsnpRsids.placements`);
2. at each placement, the CPRA ogquery's `to_cpra` forms from the HapMap3 alleles
   ``A1``/``A2`` against the Byte Genome: the allele the genome carries is REF, and a
   complement is never tried;
3. the CPRA is kept only where dbSNP names it by that rsid (`DbsnpRsids.lookup`, or
   the rsid is one `disputes.tsv.gz` lists there: ADR 0110 §1).

An rsid is carried across when exactly one placement gives such a CPRA. Every other
rsid is counted by reason, never dropped silently: placed nowhere on the primary
contigs (split into those dbSNP places only off them and those it does not hold at
all), several allele-compatible CPRAs, or an allele disagreement. Named plus
dropped equals the source's rsid count, or the tool refuses.

Every line written round-trips through ogquery's `parse_cpra` unchanged, the parse
the engine applies to a CPRA variant list, and the list is in the Variant Table's
order (chromosome rank, position, REF, ALT).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ogquery.cpra import CpraStatus, to_cpra
from ogquery.cpra_query import parse_cpra
from ogquery.genome import ByteGenome
from ogquery.identity import AUTOSOMES, chromosome_rank

# The one reader of the derived dbSNP table: its layout is the engine's (#524).
from opengwasdb.variants.dbsnp import DbsnpRsids

#: The primary contigs' labels by the contig code a dbSNP placement carries.
LABEL_OF_RANK: dict[int, str] = {
    chromosome_rank(label): label for label in (*AUTOSOMES, "X", "Y", "MT")
}
SOURCE_HEADER: tuple[str, ...] = ("SNP", "A1", "A2")

DROP_REASONS: tuple[str, ...] = (
    "absent_from_dbsnp",
    "off_primary_contigs",
    "several_cpras",
    "allele_disagreement",
)


#: Counts recorded beside the reasons, zero included: they explain, they do not balance.
SUBCOUNTS: tuple[str, ...] = (
    "allele_disagreement.allele_not_reference",
    "allele_disagreement.cpra_not_named_by_rsid",
    "named_via_merge",
    "named_at_disputed_cpra",
    "placed_at_several_sites",
)


class DerivationError(Exception):
    """The derivation cannot be trusted; nothing is written."""


class Table(Protocol):
    """What the derivation reads of `DbsnpRsids`."""

    def merged_into(self, rsids: Iterable[int]) -> dict[int, int]: ...

    def placements(self, rsids: Iterable[int]) -> Mapping[int, frozenset[tuple[int, int]]]: ...

    def lookup(self, cpras: Sequence[str]) -> Any: ...

    def listed_at(self, cpra: str) -> frozenset[int]: ...


@dataclass(frozen=True)
class SourceRow:
    rsid: int
    a1: str
    a2: str


@dataclass
class Derivation:
    """The CPRA each carried rsid became, and every count the declaration records."""

    cpras: list[str]
    counts: dict[str, int]
    drops: dict[str, list[int]] = field(default_factory=dict)


def parse_rsid(text: str, where: str) -> int:
    digits = text[2:]
    if not text.startswith("rs") or not (digits.isascii() and digits.isdigit()) or digits[0] == "0":
        raise DerivationError(f"{where}: {text!r} is not an rs identifier")
    return int(digits)


def read_source(path: Path) -> list[SourceRow]:
    """The LDSC rows, refused on a wrong header, a repeated rsid or a non-SNV allele."""
    rows: list[SourceRow] = []
    seen: set[int] = set()
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        header = tuple(handle.readline().split())
        if header != SOURCE_HEADER:
            raise DerivationError(f"{path}: header {header!r}, not {SOURCE_HEADER!r}")
        for number, line in enumerate(handle, start=2):
            fields = line.split()
            if len(fields) != 3:
                raise DerivationError(f"{path}:{number}: {line.rstrip()!r} is not SNP A1 A2")
            rsid = parse_rsid(fields[0], f"{path}:{number}")
            a1, a2 = fields[1].upper(), fields[2].upper()
            if a1 == a2 or a1 not in "ACGT" or a2 not in "ACGT" or len(a1) != 1 or len(a2) != 1:
                raise DerivationError(f"{path}:{number}: alleles {a1!r}/{a2!r} are not an SNV")
            if rsid in seen:
                raise DerivationError(f"{path}:{number}: rs{rsid} is listed twice")
            seen.add(rsid)
            rows.append(SourceRow(rsid, a1, a2))
    if not rows:
        raise DerivationError(f"{path}: no rsids")
    return rows


def _candidates(
    rows: Sequence[SourceRow],
    current: Mapping[int, int],
    placements: Mapping[int, frozenset[tuple[int, int]]],
    genome: Any,
    counts: Counter[str],
) -> dict[int, list[str]]:
    """Each placed rsid's CPRAs formed from its HapMap3 alleles on the Byte Genome."""
    formed: dict[int, list[str]] = {}
    for row in rows:
        sites = placements.get(current[row.rsid], frozenset())
        if not sites:
            continue
        if len(sites) > 1:
            counts["placed_at_several_sites"] += 1
        formed[row.rsid] = []
        for rank, position in sorted(sites):
            result = to_cpra(LABEL_OF_RANK[rank], position, row.a1, row.a2, sequence=genome)
            if result.status is CpraStatus.OK:
                formed[row.rsid].append(str(result.cpra))
    return formed


def _named_by(
    table: Table, formed: Mapping[int, list[str]], current: Mapping[int, int], disputed: set[int]
) -> dict[int, list[str]]:
    """The formed CPRAs dbSNP names by the rsid itself, or lists it at in a dispute
    (an rsid named only through a dispute is added to ``disputed``)."""
    flat = [(rsid, cpra) for rsid, cpras in formed.items() for cpra in cpras]
    found = table.lookup([cpra for _, cpra in flat])
    named: dict[int, list[str]] = {rsid: [] for rsid in formed}
    for i, (rsid, cpra) in enumerate(flat):
        wanted = current[rsid]
        if bool(found.named[i]) and int(found.rsid[i]) == wanted:
            named[rsid].append(cpra)
        elif bool(found.named[i]) and wanted in table.listed_at(cpra):
            named[rsid].append(cpra)
            disputed.add(rsid)
    return named


def derive(
    rows: Sequence[SourceRow],
    table: Table,
    genome: Any,
    off_primary: Callable[[frozenset[int]], frozenset[int]] | None = None,
) -> Derivation:
    """Each rsid's CPRA, or the reason it has none. ``off_primary`` is given the
    (current) rsids placed nowhere on the primary contigs and answers those dbSNP
    places on another contig: they are `off_primary_contigs`, the rest
    `absent_from_dbsnp`."""
    counts: Counter[str] = Counter({name: 0 for name in SUBCOUNTS})
    merged = table.merged_into(row.rsid for row in rows)
    current = {row.rsid: merged.get(row.rsid, row.rsid) for row in rows}
    placements = table.placements(set(current.values()))
    formed = _candidates(rows, current, placements, genome, counts)
    disputed: set[int] = set()
    named = _named_by(table, formed, current, disputed)
    unplaced = frozenset(current[row.rsid] for row in rows if row.rsid not in formed)
    off_primary_held = off_primary(unplaced) if off_primary is not None and unplaced else frozenset()

    drops: dict[str, list[int]] = {reason: [] for reason in DROP_REASONS}
    cpras: dict[str, int] = {}
    for row in rows:
        wanted = current[row.rsid]
        if row.rsid not in formed:
            reason = "off_primary_contigs" if wanted in off_primary_held else "absent_from_dbsnp"
            drops[reason].append(row.rsid)
            continue
        hits = named[row.rsid]
        if len(hits) > 1:
            drops["several_cpras"].append(row.rsid)
            continue
        if not hits:
            drops["allele_disagreement"].append(row.rsid)
            subreason = "allele_not_reference" if not formed[row.rsid] else "cpra_not_named_by_rsid"
            counts[f"allele_disagreement.{subreason}"] += 1
            continue
        cpra = hits[0]
        if cpra in cpras:
            raise DerivationError(
                f"rs{row.rsid} and rs{cpras[cpra]} both become {cpra}: the list would repeat it"
            )
        cpras[cpra] = row.rsid
        if wanted != row.rsid:
            counts["named_via_merge"] += 1
        if row.rsid in disputed:
            counts["named_at_disputed_cpra"] += 1

    named_count = len(cpras)
    dropped = sum(len(rsids) for rsids in drops.values())
    if named_count + dropped != len(rows):
        raise DerivationError(
            f"{named_count} named + {dropped} dropped != {len(rows)} source rsids"
        )
    ordered = sorted(cpras, key=_variant_table_order)
    for cpra in ordered:
        if parse_cpra(cpra).cpra != cpra:
            raise DerivationError(f"{cpra!r} is not a normal CPRA")
    result = {"source_rsids": len(rows), "named": named_count}
    result.update({reason: len(drops[reason]) for reason in DROP_REASONS})
    result.update(sorted(counts.items()))
    return Derivation(cpras=ordered, counts=result, drops=drops)


def _variant_table_order(cpra: str) -> tuple[int, int, str, str]:
    chrom, pos, ref, alt = cpra.split(":")
    return chromosome_rank(chrom), int(pos), ref, alt


def off_primary_ids(vcf: Path, contigs: Iterable[str], wanted: frozenset[int]) -> frozenset[int]:
    """Which of ``wanted`` dbSNP's VCF holds on ``contigs`` (those the table excluded)."""
    import pysam

    targets = {f"rs{rsid}": rsid for rsid in wanted}
    found: set[int] = set()
    # dbSNP INFO holds UTF-8 (submitter names); only the ID column is read.
    with pysam.TabixFile(str(vcf), encoding="latin-1") as handle:
        held = set(handle.contigs)
        for contig in contigs:
            if contig not in held:
                continue
            for line in handle.fetch(contig):
                rsid = targets.get(line.split("\t", 3)[2])
                if rsid is not None:
                    found.add(rsid)
    return frozenset(found)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _input_identities(source: Path, dbsnp: Path, table: DbsnpRsids, genome: ByteGenome) -> dict[str, Any]:
    recorded = table.provenance["byte_genome"]["sequence_digest"]
    digest = genome.digest()
    if digest != recorded:
        raise DerivationError(
            f"{genome.path}: sequence digest {digest}, but {dbsnp} was derived on {recorded}"
        )
    dbsnp_release = table.provenance["dbsnp"]
    return {
        "source": {
            "path": str(source),
            "sha256": sha256_file(source),
            "md5": md5_file(source),
            "bytes": source.stat().st_size,
        },
        "dbsnp_table": {
            "path": str(dbsnp),
            "format": table.provenance["format"],
            "format_version": table.provenance["format_version"],
            "dbsnp_build": dbsnp_release["dbSNP_BUILD_ID"],
            "file_date": dbsnp_release["fileDate"],
            "provenance_sha256": sha256_file(dbsnp / "provenance.json"),
        },
        "byte_genome": {
            "path": str(genome.path),
            "assembly": genome.assembly,
            "sequence_digest": digest,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path,
                        default=Path("/data/opengwasdb/reference/hapmap3-hg38/w_hm3.snplist.gz"))
    parser.add_argument("--dbsnp", type=Path,
                        default=Path("/data/opengwasdb/reference/dbsnp/157/derived/cpra-rsids-v4b"))
    parser.add_argument("--byte-genome", type=Path,
                        default=Path("/data/opengwasdb/reference/grch38/GRCh38.primary.bytes"))
    parser.add_argument("--output", type=Path, required=True, help="the CPRA list to write (must not exist)")
    parser.add_argument("--counts", type=Path, required=True, help="the counts and identities, as JSON")
    args = parser.parse_args(argv)

    try:
        if args.output.exists():
            raise DerivationError(f"{args.output} exists; never overwritten")
        rows = read_source(args.source)
        table = DbsnpRsids(args.dbsnp)
        with ByteGenome.open(args.byte_genome) as genome:
            identities = _input_identities(args.source, args.dbsnp, table, genome)
            excluded = list(table.provenance["excluded_contigs"]["records_by_contig"])
            vcf = Path(table.provenance["dbsnp"]["vcf"]["path"])
            result = derive(
                rows, table, genome, lambda unplaced: off_primary_ids(vcf, excluded, unplaced)
            )
    except DerivationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2

    body = "".join(f"{cpra}\n" for cpra in result.cpras).encode("ascii")
    temporary = args.output.with_name(args.output.name + ".partial")
    temporary.write_bytes(body)
    temporary.rename(args.output)
    report = {
        "output": {
            "path": str(args.output),
            "sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body),
            "rows": len(result.cpras),
        },
        "inputs": identities,
        "counts": result.counts,
        "dropped": {reason: [f"rs{r}" for r in rsids] for reason, rsids in result.drops.items()},
    }
    args.counts.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(report["counts"], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
