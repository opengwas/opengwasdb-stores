#!/usr/bin/env python3
"""A gene-level BESD file set's ``.epi`` -> Source Metadata Table, for a study with one stated sample size (ADR 0036).

One row per probe, an Ensembl gene. ``source_analysis_id`` and ``source_probe_id`` are
the probe as the file spells it, version and all, because ``build-ragged-besd`` names
the Analysis by it. The label is the ``.epi``'s gene symbol, or the probe where it has
none. The target is the unversioned gene, at the probe's position, a one-base span.
The sample size, tissue and publication are the operator's statements, written on every
row: a BESD file set records none of them. Ancestry is never declared (it is measured).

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
import re
import sys
from pathlib import Path
from typing import Sequence

from manifest_generation.connector_tsv import raise_problems, write_connector
from manifest_generation.source_inventory import InventoryError
from manifest_generation.source_metadata_table import (
    SOURCE_METADATA_TABLE,
    TARGET_CHROMOSOMES,
    load_source_metadata_table,
)

OUTPUT_COLUMNS: tuple[str, ...] = (
    "source_analysis_id", "source_probe_id", "source_trait_label", "study_design", "sample_size",
    "first_author", "publication_pmid", "tissue", "target_ensembl_gene_id", "target_chromosome",
    "target_start", "target_end",
)
EPI_COLUMNS = 6
_GENE = re.compile(r"\A(ENSG\d{11})(?:\.\d+)?\Z")


class AdapterError(InventoryError):
    """The ``.epi`` cannot be converted into a valid Source Metadata Table."""


def convert(
    prefix: Path, out: Path, *, sample_size: int, tissue: str, first_author: str, publication_pmid: str
) -> int:
    """Write the Source Metadata Table for the file set at ``prefix``, load it back, and return its rows."""
    epi, out = Path(f"{prefix}.epi"), Path(out)
    if out.exists():
        raise AdapterError(f"{out} exists: a recorded table is not rewritten")
    if not epi.is_file():
        raise AdapterError(f".epi not found: {epi}")
    for name, value in (("tissue", tissue), ("first_author", first_author)):
        if not value.strip() or value != value.strip():
            raise AdapterError(f"{name} {value!r} is empty or padded")
    if not (publication_pmid.isascii() and publication_pmid.isdigit()):
        raise AdapterError(f"publication_pmid {publication_pmid!r} is not a PubMed id (digits only)")
    if sample_size < 1:
        raise AdapterError(f"sample_size {sample_size} is not a whole number from 1")
    study = {
        "study_design": "quantitative", "sample_size": str(sample_size), "first_author": first_author,
        "publication_pmid": publication_pmid, "tissue": tissue,
    }
    rows: list[dict[str, str]] = []
    problems: list[str] = []
    seen: set[str] = set()
    for number, line in enumerate(epi.read_text(encoding="utf-8").splitlines(), start=1):
        fields = [field.strip() for field in line.split("\t")]
        found = _problems(fields, seen)
        problems += [f"line {number}: {problem}" for problem in found]
        if found:
            continue
        chromosome, probe, _distance, position, symbol, _orientation = fields
        seen.add(probe)
        rows.append({
            **study, "source_analysis_id": probe, "source_probe_id": probe,
            "source_trait_label": probe if symbol in ("", "NA") else symbol,
            "target_ensembl_gene_id": probe.partition(".")[0], "target_chromosome": chromosome,
            "target_start": position, "target_end": position,
        })
    if problems or not rows:
        raise_problems(AdapterError, f".epi {epi}", problems or ["no probes"])
    write_connector(out, SOURCE_METADATA_TABLE, OUTPUT_COLUMNS, rows)
    try:
        load_source_metadata_table(out)
    except InventoryError:
        out.unlink()
        raise
    return len(rows)


def _problems(fields: Sequence[str], seen: set[str]) -> list[str]:
    """Why an ``.epi`` line cannot be a row."""
    if len(fields) != EPI_COLUMNS:
        return [f"{len(fields)} column(s), not {EPI_COLUMNS}"]
    chromosome, probe, _distance, position = fields[:4]
    checks = (
        (_GENE.match(probe) is None, f"probe {probe!r} is no Ensembl gene"),
        (probe in seen, f"probe {probe} repeated"),
        (chromosome not in TARGET_CHROMOSOMES, f"chromosome {chromosome!r} is not in the vocabulary"),
        (not (position.isascii() and position.isdigit() and int(position) > 0),
         f"base pair {position!r} is not a whole number from 1"),
    )
    return [problem for wrong, problem in checks if wrong]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--prefix", required=True, type=Path, help="the BESD file set (only its .epi is read)")
    parser.add_argument("--sample-size", required=True, type=int, help="the study's stated sample size")
    parser.add_argument("--tissue", required=True)
    parser.add_argument("--first-author", required=True)
    parser.add_argument("--publication-pmid", required=True)
    parser.add_argument("--out", required=True, type=Path, help="the Source Metadata Table to write")
    args = parser.parse_args(argv)
    try:
        rows = convert(
            args.prefix, args.out, sample_size=args.sample_size, tissue=args.tissue,
            first_author=args.first_author, publication_pmid=args.publication_pmid,
        )
    except InventoryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Source Metadata Table {args.out} written: {rows} Analyses")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
