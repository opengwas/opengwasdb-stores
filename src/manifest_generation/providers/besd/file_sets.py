#!/usr/bin/env python3
"""Write both Source Connectors for a study published as one BESD file set per tissue (#742).

The file sets are read where they are: `build-ragged-besd --file-sets` builds one Store from
all of them, so nothing is joined or copied. ``--file-sets`` is the reviewed table the release
config also names (``build.besd_file_sets``): ``besd_prefix``, ``tissue`` and ``indel_references``.
``--sample-sizes`` gives each ``tissue`` its ``sample_size``. A file set is named for its tissue,
punctuation aside, and so is the original its record names: a BESD file does not say what tissue
it is of, so two swapped labels would show nowhere else.

An Analysis is a probe in a tissue, ``<probe><separator><tissue>``, which is the name the engine
gives it. Its other facts are the ones ``source_metadata_adapter`` writes for a gene.

A file set that ``gtex_values`` corrected has its ``<prefix>.published-values.yaml`` beside it. The
original and the tool are then the lineage of each of its rows, and the files and the indel table
must still be the ones it wrote. An indel table with no such record is refused, because nothing
would show whose it is.

Usage::

    python3 -m manifest_generation.providers.besd.file_sets \\
        --file-sets <file-sets.tsv> --sample-sizes <sample-sizes.tsv> --id-separator __ \\
        --first-author GTEx --publication-pmid 32913098 --source-url https://... \\
        --acquisition-manifest <out.tsv> --source-metadata <out.tsv>
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml

from manifest_generation.acquisition_manifest import ACQUISITION_MANIFEST, members_text, pass_lineage_path
from manifest_generation.connector_tsv import write_connector
from manifest_generation.providers.besd import source_metadata_adapter as adapter
from manifest_generation.providers.besd.acquire import COLUMNS_WRITTEN
from manifest_generation.providers.eqtlgen.acquire import READY_STATUS, AcquisitionError, member_identity
from manifest_generation.source_inventory import InventoryError, atomic_write, sha256_file
from manifest_generation.source_metadata_table import SOURCE_METADATA_TABLE
from ogstores import besd_sources, record_files


def read_table(path: Path, columns: Sequence[str]) -> list[dict[str, str]]:
    with record_files.open_text(path) as handle:
        reader = csv.DictReader(handle, delimiter="\t", strict=True)
        rows = list(reader)
    if tuple(reader.fieldnames or ()) != tuple(columns) or any(None in row or None in row.values() for row in rows):
        raise AcquisitionError(f"{path} is not a table of {', '.join(columns)}")
    return rows


def read_sample_sizes(path: Path) -> dict[str, int]:
    rows = read_table(path, ("tissue", "sample_size"))
    sizes = {row["tissue"]: row["sample_size"] for row in rows}
    bad = [tissue for tissue, size in sizes.items() if not (size.isascii() and size.isdigit() and int(size) > 0)]
    if bad or len(sizes) != len(rows):
        raise AcquisitionError(f"{path} names a tissue twice, or a sample size that is not a whole number from 1: {bad}")
    return {tissue: int(size) for tissue, size in sizes.items()}


def lineage(prefix: str, members: Mapping[str, Mapping[str, Any]], indels: str) -> dict[str, str]:
    """The original and the tool of a file set ``gtex_values`` corrected; empty for one with no such record."""
    record = Path(f"{prefix}.published-values.yaml")
    if not record.is_file():
        if indels:
            raise AcquisitionError(f"{prefix} has an indel table, and no {record} to show that it is this file set's")
        return {}
    document = yaml.safe_load(record.read_text(encoding="utf-8"))
    if not {"source", "source_besd_sha256"} <= set(document):
        raise AcquisitionError(f"{record} names no original file set, so it is no lineage gtex_values wrote")
    if not _named_for(document["source"], Path(prefix).name):
        raise AcquisitionError(f"{record} names another tissue's original: {document['source']}")
    found = {"besd_sha256": members[".besd"]["sha256"], "esi_sha256": members[".esi"]["sha256"],
             "indel_references_sha256": indels}
    # gtex_values leaves the .epi as it was, and a BESD file finds its genes by their order in it.
    recorded = {**document, "epi_sha256": sha256_file(Path(f"{document['source']}.epi"))}
    found["epi_sha256"] = members[".epi"]["sha256"]
    if changed := [key for key, value in found.items() if recorded[key] != value]:
        raise AcquisitionError(f"{prefix} is not the file set {record} describes: another {', '.join(changed)}")
    return {
        "original_location": document["source"], "original_sha256": document["source_besd_sha256"],
        "reformat_tool": document["written_by"],
    }


def write(
    sets: Sequence[Mapping[str, str]], sample_sizes: Mapping[str, int], *, separator: str, first_author: str,
    publication_pmid: str, source_url: str, acquisition_manifest: Path, source_metadata: Path, workers: int = 8,
) -> int:
    """Write both connectors, neither over an existing one; return their rows."""
    for out in (acquisition_manifest, source_metadata, pass_lineage_path(acquisition_manifest)):
        if record_files.stored(out).exists():
            raise AcquisitionError(f"{out} exists: a recorded acquisition is not rewritten")
    tissues = [entry["tissue"] for entry in sets]
    if sorted(tissues) != sorted(sample_sizes):
        raise AcquisitionError(f"the file sets and the sample sizes name different tissues: {sorted(set(tissues) ^ set(sample_sizes))}")
    if misnamed := [f"{entry[besd_sources.PREFIX_KEY]} ({entry['tissue']})" for entry in sets
                    if not _named_for(entry[besd_sources.PREFIX_KEY], entry["tissue"])]:
        raise AcquisitionError(f"{len(misnamed)} file set(s) are not named for their tissue: {', '.join(misnamed[:5])}")
    with ThreadPoolExecutor(workers) as pool:
        found = list(pool.map(lambda entry: _identity(entry), sets))
    acquired: list[dict[str, str]] = []
    counts: list[int] = []
    described: list[dict[str, str]] = []
    for entry, (members, source, _indels) in zip(sets, found, strict=True):
        prefix, tissue = entry[besd_sources.PREFIX_KEY], entry["tissue"]
        shared = {
            "status": READY_STATUS, "location": prefix, "bytes": str(members[".besd"]["bytes"]),
            "sha256": members[".besd"]["sha256"], "members": members_text(members), "source_url": source_url, **source,
        }
        genes = adapter.gene_rows(Path(prefix), sample_size=sample_sizes[tissue], tissue=tissue,
                                  first_author=first_author, publication_pmid=publication_pmid)
        counts.append(len(genes))
        for row in genes:
            probe = row["source_probe_id"]
            analysis_id = f"{probe}{separator}{tissue}"
            described.append({**row, "source_analysis_id": analysis_id})
            acquired.append({"original_location": "", "original_sha256": "", "reformat_tool": "", **shared,
                             "source_analysis_id": analysis_id, "source_probe_id": probe})
    write_connector(acquisition_manifest, ACQUISITION_MANIFEST, COLUMNS_WRITTEN, acquired)
    write_connector(source_metadata, SOURCE_METADATA_TABLE, adapter.OUTPUT_COLUMNS, described)
    document = {
        "acquisition_manifest": str(acquisition_manifest), "sha256": record_files.sha256(acquisition_manifest),
        "rows": len(acquired), "readiness_counts": {READY_STATUS: len(acquired)},
        "written_by": f"manifest_generation.providers.besd.file_sets sha256:{sha256_file(Path(__file__))}",
        "file_sets": [
            {**entry, "sample_size": sample_sizes[entry["tissue"]], "analyses": count,
             "bytes": {suffix.removeprefix("."): member["bytes"] for suffix, member in members.items()}, **source,
             besd_sources.SHA256_KEY: {
                 **{suffix.removeprefix("."): member["sha256"] for suffix, member in members.items()},
                 **({besd_sources.INDELS_KEY: indels} if indels else {})}}
            for entry, count, (members, source, indels) in zip(sets, counts, found, strict=True)
        ],
        "source_url": source_url,
    }
    atomic_write(pass_lineage_path(acquisition_manifest), yaml.safe_dump(document, sort_keys=False, width=100))
    return len(acquired)


def _named_for(prefix: str, tissue: str) -> bool:
    return re.sub("[^A-Za-z0-9]", "_", Path(prefix).name) == re.sub("[^A-Za-z0-9]", "_", tissue)


def _identity(entry: Mapping[str, str]) -> tuple[dict[str, dict[str, Any]], dict[str, str], str]:
    members = member_identity(Path(entry[besd_sources.PREFIX_KEY]))
    table = entry.get(besd_sources.INDELS_KEY)
    indels = sha256_file(Path(table)) if table else ""
    return members, lineage(entry[besd_sources.PREFIX_KEY], members, indels), indels


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file-sets", required=True, type=Path)
    parser.add_argument("--sample-sizes", required=True, type=Path, help="TSV: tissue, sample_size")
    parser.add_argument("--id-separator", required=True)
    parser.add_argument("--first-author", required=True)
    parser.add_argument("--publication-pmid", required=True)
    parser.add_argument("--source-url", required=True, help="where the source is published")
    parser.add_argument("--acquisition-manifest", required=True, type=Path)
    parser.add_argument("--source-metadata", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args(argv)
    try:
        rows = write(
            [{key: value for key, value in row.items() if value} for row in read_table(args.file_sets, besd_sources.COLUMNS)],
            read_sample_sizes(args.sample_sizes), separator=args.id_separator,
            first_author=args.first_author, publication_pmid=args.publication_pmid, source_url=args.source_url,
            acquisition_manifest=args.acquisition_manifest, source_metadata=args.source_metadata, workers=args.workers,
        )
    except (InventoryError, OSError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"{args.acquisition_manifest} and {args.source_metadata} written: {rows} Analyses")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
