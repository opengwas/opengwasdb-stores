#!/usr/bin/env python3
"""The Acquisition Manifest of originals lifted to GRCh38, for the region filter to read (ADR 0046 §3).

A paper whose files are on GRCh37 is downloaded (``download_originals``), converted
(``gwas_vcf_to_ssf``), and then filtered (``region_filtered_acquisition``). The filter
reads an Acquisition Manifest, and this writes the converted files' one: each ready
original's row with its lifted file in place of the original, and the lineage from the
conversion receipt. A file whose receipt names another original, or that has none, stops
it, unless ``--allow-missing`` records the Analyses not converted as failed.

The lifted file's checksum and size are the receipt's. The size is checked here; the region filter holds the file to it.

Usage:
    python3 -m manifest_generation.lifted_originals --originals <originals' manifest> \\
        --lifted-dir <gwas-vcf-to-ssf's --out-dir> --out <manifest> [--allow-missing]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Mapping

from manifest_generation.acquisition_manifest import (
    ACQUISITION_MANIFEST,
    AcquisitionEntry,
    AcquisitionManifestError,
    lifted_lineage,
    load_acquisition_manifest,
    raise_problems,
)
from manifest_generation.connector_tsv import write_connector
from manifest_generation.gwas_vcf_to_ssf import analysis_id as converted_name

COLUMNS: tuple[str, ...] = (
    "source_analysis_id", "status", "location", "bytes", "sha256", "source_url", "sidecar_location",
    "sidecar_url", "sidecar_bytes", "error", "original_location", "original_sha256", "reformat_tool", "lift",
)


def lifted_row(entry: AcquisitionEntry, row: Mapping[str, str], lifted_dir: Path) -> dict[str, str]:
    """``entry``'s row with its lifted file, refused where the receipt or the file is not this original's."""
    name = converted_name(Path(entry.location))
    receipt, lifted = lifted_dir / f"{name}.conversion.json", lifted_dir / f"{name}.h.tsv.gz"
    if not receipt.is_file():
        raise FileNotFoundError(f"{receipt} is not there: {entry.location} was not converted")
    try:
        record = json.loads(receipt.read_text(encoding="utf-8"))
        sha256, size = str(record["output_sha256"]), record["output_bytes"]
    except (ValueError, KeyError, TypeError) as exc:
        raise AcquisitionManifestError(f"{receipt}: not a conversion receipt: {exc!r}") from exc
    if not re.fullmatch("[0-9a-f]{64}", sha256):
        raise AcquisitionManifestError(f"{receipt}: output_sha256 {sha256!r} is not a sha256")
    lineage = lifted_lineage(receipt, acquired_sha256=sha256)
    if lineage["original_sha256"] != entry.sha256:
        raise AcquisitionManifestError(
            f"{receipt}: converted a file with sha256 {lineage['original_sha256']}, not {entry.location}'s {entry.sha256}")
    if not lifted.is_file():
        raise AcquisitionManifestError(f"{lifted}, which {receipt} records, is not there")
    if lifted.stat().st_size != size:
        raise AcquisitionManifestError(f"{lifted} has {lifted.stat().st_size} bytes, not the {size} {receipt} records")
    return {
        **{column: row.get(column, "") for column in COLUMNS}, "location": str(lifted),
        "bytes": str(lifted.stat().st_size), "sha256": sha256, **lineage,
    }


def write_lifted_manifest(originals: Path, lifted_dir: Path, out: Path, *, allow_missing: bool = False) -> int:
    """Write ``out``; return how many originals were not converted (none, unless ``allow_missing``)."""
    manifest = load_acquisition_manifest(originals)
    rows, problems, missing = [], [], 0
    for entry, row in zip(manifest.entries, manifest.rows):
        if not entry.ready:
            rows.append({column: row.get(column, "") for column in COLUMNS})
            continue
        try:
            rows.append(lifted_row(entry, row, Path(lifted_dir)))
        except FileNotFoundError as exc:
            missing += 1
            if not allow_missing:
                problems.append(f"{entry.source_analysis_id}: {exc}")
            rows.append(dict.fromkeys(COLUMNS, "") | {
                "source_analysis_id": entry.source_analysis_id, "status": "data_failed",
                "source_url": entry.source_url, "error": "could not be converted to GRCh38",
            })
        except AcquisitionManifestError as exc:
            problems.append(f"{entry.source_analysis_id}: {exc}")
    if problems:
        raise_problems(AcquisitionManifestError, f"lifted originals of {originals}", problems)
    write_connector(out, ACQUISITION_MANIFEST, COLUMNS, rows)
    return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--originals", required=True, type=Path)
    parser.add_argument("--lifted-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--allow-missing", action="store_true")
    args = parser.parse_args(argv)
    try:
        missing = write_lifted_manifest(args.originals, args.lifted_dir, args.out, allow_missing=args.allow_missing)
    except AcquisitionManifestError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"wrote {args.out}; {missing} original(s) not converted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
