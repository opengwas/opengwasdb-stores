#!/usr/bin/env python3
"""Write ``build-ragged-besd --indel-references``' table for a BESD file set (opengwasdb ADR 0129).

An ``.esi`` gives an indel's two alleles and the first one's frequency, and not which is
the reference. Each indel of two ACGT alleles is therefore read both ways, lifted if
it is on GRCh37, normalised both ways on GRCh38, and the reading is chosen by what is known of the two
variants in the population the study sampled (``opengwasdb to-cpra`` does the lifting):

1. one of them is a common variant of the population (``--common-variants``, a CPRA
   Variant Reference) and the other is not;
2. otherwise, one of them has the ``.esi``'s frequency, within 0.1, in an LD panel of that
   population (``--panel``) and the other does not.

An indel is left out, and so dropped by the build, when neither rule settles it, when the
two rules disagree, when the chosen variant's panel frequency is more than 0.2 from the
``.esi``'s, and when only the genome sequence would settle it (one reading fits GRCh38 and
the other does not), which opengwasdb ADR 0108 §5 declines as evidence. It is left out too
when the chosen reference allele is not GRCh37's own sequence there (``--source-fasta``):
that row cannot be the source's variant, whatever the evidence says. A GRCh38 file set
(``--source-build GRCh38``) is read the same way with no lift and no second genome:
``to-cpra`` already refuses a reading whose reference allele is not GRCh38's. The rsID is not
used: on BrainMeta about a quarter of the readings it gave disagreed with the frequencies.

The table has ``chromosome``, ``position``, ``ref``, ``alt`` in the source's build, which
the engine reads, and ``snp_id``, ``cpra`` and ``decided_by`` for a reader.
``<table>.unsettled.tsv.gz`` has the rest, as the ``.esi`` spells them (``a1``, ``a2``), and why.
``<table>.provenance.yaml`` records the inputs and how many indels each rule settled.
Chromosomes are read in parallel, one process each.

Usage:
    python3 -m manifest_generation.providers.besd.indel_references \\
        --prefix <file set> --source-fasta <GRCh37 FASTA, with its .fai> \\
        --byte-genome <GRCh38 bytes> --chain-file <hg19ToHg38 chain> \\
        --common-variants <EUR-variants.cpra.txt.gz> --panel <panel/EUR> \\
        --out <file set>.indel-references.tsv.gz --workers 22

    For a GRCh38 file set: --source-build GRCh38, without --source-fasta and --chain-file.
"""

from __future__ import annotations

import argparse
import gzip
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Mapping, Sequence

import yaml

from manifest_generation.source_inventory import InventoryError, atomic_write, sha256_file

HEADER = ("chromosome", "position", "ref", "alt", "snp_id", "cpra", "decided_by")
#: The panel's frequency matches the source's within this.
FREQUENCY_MATCH = 0.1
#: A chosen variant further than this from the source's frequency is left out.
FREQUENCY_LIMIT = 0.2
#: ``to-cpra``'s CPRA column, under the prefix it is given here.
CPRA_COLUMN = "grch38_cpra"
#: ``to-cpra`` pads a chunk's alleles to its longest, so a large chunk with one long indel is slow.
CHUNK_ROWS = "2000"
SETTLED = ("common_variant", "panel_frequency")
#: The indels that no rule settled, beside the table.
UNSETTLED_SUFFIX = ".unsettled.tsv.gz"
UNSETTLED_HEADER = ("chromosome", "position", "a1", "a2", "snp_id", "reason")


class IndelReferenceError(InventoryError):
    """The table cannot be written from these inputs."""


class NoIndelSettled(IndelReferenceError):
    """Not one of the file's indels was settled; no table is written."""


@dataclass(frozen=True)
class Resources:
    """The files the readings are judged by. A GRCh38 source has no ``source_fasta`` and no ``chain_file``."""

    source_fasta: Path | None
    byte_genome: Path
    chain_file: Path | None
    common_variants: Path
    panel: Path

    @property
    def assembly(self) -> str:
        return "GRCh38" if self.chain_file is None else "GRCh37"


@dataclass(frozen=True)
class Indel:
    """One ``.esi`` indel; ``frequency`` is ``a1``'s."""

    chromosome: str
    snp_id: str
    position: int
    a1: str
    a2: str
    frequency: float


@dataclass(frozen=True)
class Reading:
    """One way to read an indel: its CPRA ("" where GRCh38 refuses it), its ALT's source frequency."""

    ref: str
    alt: str
    cpra: str
    frequency: float


def decide(
    first: Reading, second: Reading, common: frozenset[str] | set[str], panel: Mapping[str, float]
) -> tuple[Reading | None, str]:
    """The reading the evidence chooses, or ``None``, and the rule or the reason."""
    def one_of(holds) -> Reading | None:
        kept = [reading for reading in (first, second) if holds(reading)]
        return kept[0] if len(kept) == 1 else None

    known = one_of(lambda reading: reading.cpra in common)
    matched = one_of(
        lambda reading: reading.cpra in panel and abs(panel[reading.cpra] - reading.frequency) < FREQUENCY_MATCH
    )
    if known and matched and known is not matched:
        return None, "conflict"
    chosen = known or matched
    if chosen is None:
        return None, "genome_only" if bool(first.cpra) != bool(second.cpra) else "undecided"
    if chosen.cpra in panel and abs(panel[chosen.cpra] - chosen.frequency) > FREQUENCY_LIMIT:
        return None, "frequency_disagrees"
    return chosen, SETTLED[0] if known else SETTLED[1]


def read_contig(fasta: Path, name: str) -> bytes:
    """One contig of an indexed FASTA, in upper case."""
    with open(f"{fasta}.fai", encoding="utf-8") as lines:
        index = {fields[0]: fields[1:] for fields in (line.split() for line in lines)}
    if name not in index:
        raise IndelReferenceError(f"{fasta} has no contig {name}")
    length, offset, bases, width = map(int, index[name][:4])
    with open(fasta, "rb") as handle:
        handle.seek(offset)
        sequence = handle.read(length // bases * width + length % bases).translate(None, b"\r\n").upper()
    if len(sequence) != length:
        raise IndelReferenceError(f"{fasta}: contig {name} is {len(sequence)} bases, not its index's {length}")
    return sequence


def read_indels(esi: Path) -> dict[str, list[Indel]]:
    """The ``.esi``'s indels of two ACGT alleles and a frequency, by chromosome, in file order."""
    found: dict[str, list[Indel]] = {}
    with open(esi, encoding="utf-8") as lines:
        for number, line in enumerate(lines, start=1):
            fields = line.split()
            if not fields:
                continue
            if len(fields) != 7:
                raise IndelReferenceError(f"{esi}:{number}: {len(fields)} column(s), not 7")
            chromosome, snp_id, _distance, position, a1, a2, frequency = fields
            if len(a1) == len(a2) or set(a1 + a2) - set("ACGT") or frequency == "NA":
                continue
            found.setdefault(chromosome, []).append(
                Indel(chromosome, snp_id, int(position), a1, a2, float(frequency))
            )
    return found


def _cpras(keys: list[tuple[str, int, str, str]], resources: Resources) -> list[str]:
    """The GRCh38 CPRA of each (chromosome, position, REF, ALT) on the source's build, "" where there is none."""
    with tempfile.TemporaryDirectory(prefix="indel-references-") as directory:
        table, spelt = Path(directory) / "indels.tsv", Path(directory) / "cpra.tsv"
        rows = ("\t".join((chromosome, str(position), alt, ref, ref)) for chromosome, position, ref, alt in keys)
        table.write_text("\n".join(["chr\tpos\ta1\ta2\tref", *rows]) + "\n", encoding="utf-8")
        ran = subprocess.run(
            ["opengwasdb", "to-cpra", str(table), "--byte-genome", str(resources.byte_genome),
             "--assembly", resources.assembly, "--ref-column", "ref",
             *(["--chain-file", str(resources.chain_file)] if resources.chain_file else []),
             "--prefix", "grch38_", "--output", str(spelt), "--chunk-rows", CHUNK_ROWS],
            capture_output=True, text=True, check=False,
        )
        if ran.returncode:
            raise IndelReferenceError(f"opengwasdb to-cpra failed: {ran.stderr.strip()[-2000:]}")
        with open(spelt, encoding="utf-8") as lines:
            column = next(lines).rstrip("\n").split("\t").index(CPRA_COLUMN)
            cpras = [line.rstrip("\n").split("\t")[column] for line in lines]
    if len(cpras) != len(keys):
        raise IndelReferenceError(f"opengwasdb to-cpra wrote {len(cpras)} rows for {len(keys)}")
    return cpras


def read_common_indels(path: Path) -> dict[str, frozenset[str]]:
    """The CPRA Variant Reference's indels by chromosome, in one pass: no other variant is ever asked for."""
    found: dict[str, set[str]] = {}
    with gzip.open(path, "rt", encoding="utf-8") as lines:
        for line in lines:
            name = line.rstrip("\n")
            chromosome, _, rest = name.partition(":")
            _position, _, alleles = rest.partition(":")
            ref, _, alt = alleles.partition(":")
            if len(ref) != len(alt):  # a header or comment line has no alleles, so it is passed over
                found.setdefault(chromosome, set()).add(name)
    return {chromosome: frozenset(names) for chromosome, names in found.items()}


def _panel_frequencies(directory: Path, wanted: set[str]) -> dict[str, float]:
    """ALT frequencies of the ``wanted`` variants in one chromosome's panel tables."""
    tables = sorted(directory.glob("*.tsv"))
    if not tables:
        raise IndelReferenceError(f"no panel tables in {directory}")
    found: dict[str, float] = {}
    for table in tables:
        with open(table, encoding="utf-8") as lines:
            for line in lines:
                name, _, rest = line.partition("\t")
                if name in wanted:
                    found[name] = float(rest.split("\t")[1])
    return found


def settle_chromosome(
    indels: list[Indel], common: frozenset[str], resources: Resources
) -> tuple[list[str], Counter[str]]:
    """One chromosome's table lines, and how many indels each rule or reason covers."""
    readings = []
    for ref, alt in (("a2", "a1"), ("a1", "a2")):
        keys = [(i.chromosome, i.position, getattr(i, ref), getattr(i, alt)) for i in indels]
        readings.append([
            Reading(key[2], key[3], cpra, i.frequency if alt == "a1" else 1 - i.frequency)
            for key, cpra, i in zip(keys, _cpras(keys, resources), indels)
        ])
    source = read_contig(resources.source_fasta, indels[0].chromosome) if resources.source_fasta else None
    wanted = {reading.cpra for side in readings for reading in side if reading.cpra}
    panel = _panel_frequencies(resources.panel / indels[0].chromosome, wanted)
    lines: list[str] = []
    unsettled: list[str] = []
    counts: Counter[str] = Counter()
    for indel, first, second in zip(indels, *readings):
        chosen, how = decide(first, second, common, panel)
        if chosen and source is not None and not source.startswith(chosen.ref.encode(), indel.position - 1):
            chosen, how = None, "not_source_reference"
        counts[how] += 1
        if chosen is not None:
            row = (indel.chromosome, indel.position, chosen.ref, chosen.alt, indel.snp_id, chosen.cpra, how)
            lines.append("\t".join(map(str, row)))
        else:
            row = (indel.chromosome, indel.position, indel.a1, indel.a2, indel.snp_id, how)
            unsettled.append("\t".join(map(str, row)))
    return lines, unsettled, counts


def write_table(prefix: Path, out: Path, resources: Resources, *, workers: int = 1) -> dict[str, int]:
    """Write the table and its provenance for the file set at ``prefix``; return the counts."""
    esi, out = Path(f"{prefix}.esi"), Path(out)
    rest = Path(f"{out}{UNSETTLED_SUFFIX}")
    for path in (out, rest):
        if path.exists():
            raise IndelReferenceError(f"{path} exists: a recorded table is not rewritten")
    by_chromosome = read_indels(esi)
    if not by_chromosome:
        raise IndelReferenceError(f"{esi} has no indels")
    held = read_common_indels(resources.common_variants)
    common = [held.get(chromosome, frozenset()) for chromosome in by_chromosome]
    with ProcessPoolExecutor(min(workers, len(by_chromosome))) as pool:
        settled = list(pool.map(partial(settle_chromosome, resources=resources), by_chromosome.values(), common))
    counts = sum((found for _, _, found in settled), Counter())
    if not any(lines for lines, _, _ in settled):
        raise NoIndelSettled(f"{esi}: no indel was settled: {dict(counts)}")
    for path, header, part in ((out, HEADER, 0), (rest, UNSETTLED_HEADER, 1)):
        text = "\n".join(["\t".join(header), *(line for found in settled for line in found[part])]) + "\n"
        with open(path, "xb") as raw, gzip.GzipFile("", "wb", fileobj=raw, mtime=0) as packed:
            packed.write(text.encode())
    document = {
        "written_by": f"manifest_generation.providers.besd.indel_references sha256:{sha256_file(Path(__file__))}",
        "esi": {"path": str(esi), "sha256": sha256_file(esi)},
        "source_build": resources.assembly,
        "source_fasta": str(resources.source_fasta) if resources.source_fasta else None,
        "byte_genome": str(resources.byte_genome),
        "chain_file": str(resources.chain_file) if resources.chain_file else None,
        "common_variants": {
            "path": str(resources.common_variants), "sha256": sha256_file(resources.common_variants),
        },
        "panel": str(resources.panel),
        "table": {"path": str(out), "sha256": sha256_file(out)},
        "unsettled": {"path": str(rest), "sha256": sha256_file(rest)},
        "indels": sum(counts.values()),
        "named": sum(counts[rule] for rule in SETTLED),
        "counts": dict(sorted(counts.items())),
    }
    atomic_write(Path(f"{out}.provenance.yaml"), yaml.safe_dump(document, sort_keys=False, width=100))
    return dict(counts)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--prefix", required=True, type=Path, help="the BESD file set (only its .esi is read)")
    parser.add_argument("--source-build", choices=("GRCh37", "GRCh38"), default="GRCh37")
    parser.add_argument("--source-fasta", type=Path, help="GRCh37 source only: contigs named as the .esi names them")
    parser.add_argument("--byte-genome", required=True, type=Path)
    parser.add_argument("--chain-file", type=Path, help="GRCh37 source only")
    parser.add_argument("--common-variants", required=True, type=Path, help="a gzipped CPRA Variant Reference")
    parser.add_argument("--panel", required=True, type=Path, help="an LD panel's ancestry directory of CPRA tables")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args(argv)
    lifted = args.source_build == "GRCh37"
    if any((given is None) == lifted for given in (args.source_fasta, args.chain_file)):
        parser.error("--source-fasta and --chain-file are needed for a GRCh37 source, and only for one")
    resources = Resources(args.source_fasta, args.byte_genome, args.chain_file, args.common_variants, args.panel)
    try:
        counts = write_table(args.prefix, args.out, resources, workers=args.workers)
    except (InventoryError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"{args.out}: {sum(counts[r] for r in SETTLED if r in counts)} of {sum(counts.values())} indels named; {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
