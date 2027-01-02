#!/usr/bin/env python3
"""A gene-level BESD file set's ``.epi`` -> Source Metadata Table, (ADR 0036).

One row per probe, an Ensembl gene. ``source_analysis_id`` and ``source_probe_id`` are
the probe as the file spells it, version and all, because ``build-ragged-besd`` names
the Analysis by it. The label is the ``.epi``'s gene symbol, or the probe where it has
none. The target is the unversioned gene, at the probe's position, a one-base span.
The tissue and publication are the operator's statements, written on every row: a BESD
file set records none of them. So is the sample size (``--sample-size``), unless the study
publishes one for each probe (``--sample-size-table``: ``source_probe_id``,
``sample_size``, as ``published_values`` writes it), which must then name every probe. Ancestry is never declared (it is measured).

LeafCutter names an intron ``15:74590003:74591151:clu_111723_+``. An Analysis id holds no
``:`` or ``+``, so its probe is ``15_74590003_74591151_clu_111723_plus`` (``intron_probe``) and
the study's name is its ``target_assay_id``. With ``--introns``, the study's own table of them (``phenotype_id``,
``gene_id``, ``gene_name``, the genes comma-separated), each Analysis is an intron: the target
span is the intron's, the label says that and its genes' symbols, and the target gene is given
only where there is one. (A target symbol would become the label, the same for a gene's every intron.)

Any probe the table cannot describe fails the adapter, by line: one that is no Ensembl
gene, a chromosome outside the vocabulary, a position that is not a whole number from 1,
a repeat. An existing table is not rewritten.

Usage:
    python3 -m manifest_generation.providers.besd.source_metadata_adapter \\
        --prefix <file set> --sample-size 2443 --tissue brain_cortex \\
        --first-author Qi --publication-pmid 35982161 --out <source-metadata.tsv>
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path
from typing import Mapping, Sequence

from manifest_generation.connector_tsv import raise_problems, write_connector
from manifest_generation.source_inventory import InventoryError
from manifest_generation.source_metadata_table import (
    SOURCE_METADATA_TABLE,
    TARGET_CHROMOSOMES,
    load_source_metadata_table,
)
from ogstores import record_files

OUTPUT_COLUMNS: tuple[str, ...] = (
    "source_analysis_id", "source_probe_id", "source_trait_label", "study_design", "sample_size",
    "first_author", "publication_pmid", "tissue", "target_ensembl_gene_id", "target_chromosome",
    "target_start", "target_end",
)
#: The columns an intron's row adds.
INTRON_COLUMNS: tuple[str, ...] = ("target_assay_id",)
EPI_COLUMNS = 6
_GENE = re.compile(r"\A(ENSG\d{11})(?:\.\d+)?\Z")
_INTRON = re.compile(r"\A([^:]+):([1-9]\d*):([1-9]\d*):(clu_\d+)_([+-])\Z")


def intron_probe(name: str) -> str:
    """The probe of an intron LeafCutter names ``name``; any other name is its own probe."""
    intron = _INTRON.match(name)
    return name if intron is None else "_".join([*intron.groups()[:4], {"+": "plus", "-": "minus"}[intron[5]]])


class AdapterError(InventoryError):
    """The ``.epi`` cannot be converted into a valid Source Metadata Table."""


def convert(
    prefix: Path, out: Path, *, sample_size: int | Mapping[str, int], tissue: str, first_author: str, publication_pmid: str,
    introns: Mapping[str, tuple[str, str, str]] | None = None,
) -> int:
    """Write the Source Metadata Table for the file set at ``prefix``, load it back, and return its rows."""
    out = Path(out)
    if record_files.stored(out).exists():
        raise AdapterError(f"{out} exists: a recorded table is not rewritten")
    rows = gene_rows(prefix, sample_size=sample_size, tissue=tissue, first_author=first_author,
                     publication_pmid=publication_pmid, introns=introns)
    write_connector(out, SOURCE_METADATA_TABLE, OUTPUT_COLUMNS + (() if introns is None else INTRON_COLUMNS), rows)
    try:
        load_source_metadata_table(out)
    except InventoryError:
        record_files.stored(out).unlink()
        raise
    return len(rows)


def gene_rows(
    prefix: Path, *, sample_size: int | Mapping[str, int], tissue: str, first_author: str, publication_pmid: str,
    introns: Mapping[str, tuple[str, str, str]] | None = None,
) -> list[dict[str, str]]:
    """The table's rows for the file set at ``prefix``, one a probe, or a refusal naming what is wrong."""
    epi = Path(f"{prefix}.epi")
    if not epi.is_file():
        raise AdapterError(f".epi not found: {epi}")
    for name, value in (("tissue", tissue), ("first_author", first_author)):
        if not value.strip() or value != value.strip():
            raise AdapterError(f"{name} {value!r} is empty or padded")
    if not (publication_pmid.isascii() and publication_pmid.isdigit()):
        raise AdapterError(f"publication_pmid {publication_pmid!r} is not a PubMed id (digits only)")
    stated = [sample_size] if isinstance(sample_size, int) else sample_size.values()
    if any(size < 1 for size in stated):
        raise AdapterError(f"sample_size {min(stated)} is not a whole number from 1")
    study = {
        "study_design": "quantitative", "first_author": first_author,
        "publication_pmid": publication_pmid, "tissue": tissue,
    }
    rows: list[dict[str, str]] = []
    problems: list[str] = []
    seen: set[str] = set()
    for number, line in enumerate(epi.read_text(encoding="utf-8").splitlines(), start=1):
        fields = [field.strip() for field in line.split("\t")]
        found = _problems(fields, seen, introns)
        if not found and not isinstance(sample_size, int) and fields[1] not in sample_size:
            found = [f"probe {fields[1]} has no sample size"]
        problems += [f"line {number}: {problem}" for problem in found]
        if found:
            continue
        chromosome, probe, _distance, position, symbol, _orientation = fields
        seen.add(probe)
        rows.append({
            **study, "source_analysis_id": probe,
            "sample_size": str(sample_size if isinstance(sample_size, int) else sample_size[probe]), "source_probe_id": probe,
            "target_chromosome": chromosome,
            **(_gene(probe, symbol, position) if introns is None else _intron(*introns[probe])),
        })
    if problems or not rows:
        raise_problems(AdapterError, f".epi {epi}", problems or ["no probes"])
    return rows


def _gene(probe: str, symbol: str, position: str) -> dict[str, str]:
    return {
        "source_trait_label": probe if symbol in ("", "NA") else symbol,
        "target_ensembl_gene_id": probe.partition(".")[0], "target_start": position, "target_end": position,
    }


def _intron(name: str, genes: str, symbols: str) -> dict[str, str]:
    chromosome, start, end = _INTRON.match(name).groups()[:3]
    return {
        "target_assay_id": name,
        "source_trait_label": f"{symbols} intron {chromosome}:{start}-{end}",
        "target_ensembl_gene_id": "" if "," in genes else genes, "target_start": start, "target_end": end,
    }


def read_introns(path: Path) -> dict[str, tuple[str, str, str]]:
    """By probe, each intron's name in the study, its genes and their symbols, both comma-separated."""
    with open(path, encoding="utf-8", newline="") as lines:
        table = csv.DictReader(lines, delimiter="\t", quoting=csv.QUOTE_NONE)
        missing = {"phenotype_id", "gene_id", "gene_name"} - set(table.fieldnames or ())
        if missing:
            raise AdapterError(f"{path} has no column {', '.join(sorted(missing))}")
        rows = list(table)
    introns = {intron_probe(row["phenotype_id"]): (row["phenotype_id"], row["gene_id"], row["gene_name"]) for row in rows}
    if len(introns) != len(rows):
        raise AdapterError(f"{path} names an intron twice")
    for name, genes, symbols in introns.values():
        split = genes.split(",")
        if not all(_GENE.match(gene) and "." not in gene for gene in split) or len(symbols.split(",")) != len(split) or not all(symbols.split(",")):
            raise AdapterError(f"{path}: {name} has genes {genes!r} and symbols {symbols!r}")
    return introns


def read_sample_sizes(path: Path) -> dict[str, int]:
    """A table of ``source_probe_id`` and ``sample_size``."""
    header, *lines = Path(path).read_text(encoding="utf-8").splitlines()
    rows = [line.split("\t") for line in lines]
    if header != "source_probe_id\tsample_size" or any(len(row) != 2 or not row[1].isdigit() for row in rows):
        raise AdapterError(f"{path} is not a table of source_probe_id and sample_size")
    sizes = {probe: int(size) for probe, size in rows}
    if len(sizes) != len(rows):
        raise AdapterError(f"{path} names a probe twice")
    return sizes


def _problems(fields: Sequence[str], seen: set[str], introns: Mapping[str, tuple[str, str, str]] | None) -> list[str]:
    """Why an ``.epi`` line cannot be a row."""
    if len(fields) != EPI_COLUMNS:
        return [f"{len(fields)} column(s), not {EPI_COLUMNS}"]
    chromosome, probe, _distance, position = fields[:4]
    if introns is None:
        named = (_GENE.match(probe) is None, f"probe {probe!r} is no Ensembl gene")
    else:
        intron = _INTRON.match(introns[probe][0]) if probe in introns else None
        fits = intron and intron[1] == chromosome and position.isdigit() and int(intron[2]) <= int(position) <= int(intron[3])
        named = (not fits, f"probe {probe!r} is no intron of {chromosome!r} that the study's table names")
    checks = (
        named,
        (probe in seen, f"probe {probe} repeated"),
        (chromosome not in TARGET_CHROMOSOMES, f"chromosome {chromosome!r} is not in the vocabulary"),
        (not (position.isascii() and position.isdigit() and int(position) > 0),
         f"base pair {position!r} is not a whole number from 1"),
    )
    return [problem for wrong, problem in checks if wrong]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--prefix", required=True, type=Path, help="the BESD file set (only its .epi is read)")
    size = parser.add_mutually_exclusive_group(required=True)
    size.add_argument("--sample-size", type=int, help="the study's stated sample size")
    size.add_argument("--sample-size-table", type=Path, help="each probe's published sample size")
    parser.add_argument("--tissue", required=True)
    parser.add_argument("--first-author", required=True)
    parser.add_argument("--publication-pmid", required=True)
    parser.add_argument("--out", required=True, type=Path, help="the Source Metadata Table to write")
    parser.add_argument("--introns", type=Path, help="the probes are introns, and this is the study's table of them")
    args = parser.parse_args(argv)
    try:
        sizes = args.sample_size if args.sample_size_table is None else read_sample_sizes(args.sample_size_table)
        rows = convert(
            args.prefix, args.out, sample_size=sizes, tissue=args.tissue,
            first_author=args.first_author, publication_pmid=args.publication_pmid,
            introns=None if args.introns is None else read_introns(args.introns),
        )
    except InventoryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Source Metadata Table {args.out} written: {rows} Analyses")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
