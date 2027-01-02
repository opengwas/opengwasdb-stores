#!/usr/bin/env python3
"""Download the authors' original files of GWAS Catalog studies, each held to EBI's own md5sum.txt.

For a region-filtered release (``region_filtered_acquisition``): it takes the
Analyses of one or more ``store_key`` groups of the Source Metadata Table,
downloads each one's original file with its ``-meta.yaml``, and writes the
originals' Acquisition Manifest that the region filter reads. EBI's harmonised
copies are read instead with ``--subdirectory harmonised/``.

EBI's checksum of a ``-meta.yaml`` is not held to: it lists an older file's than the
one it serves (GCST90032172, 1 January 2027).

Re-running resumes: a finished file is checked against EBI's checksum and kept,
a part-downloaded one continues. A file that cannot be fetched, or whose bytes
are not EBI's or do not decompress, is ``data_failed`` in the manifest with the reason, and the run exits 1.

``--md5sums`` reads each study's ``md5sum.txt`` from a copy of EBI's directory tree. One
``rsync --files-from`` of ``rsync://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/``
copies thousands in seconds, where asking for each over HTTPS takes hours.

Usage:
    python3 -m manifest_generation.providers.gwas_catalog.download_originals \\
        --source-metadata-table <table> --store-key ragged__pmid-35115689__European \\
        --pattern '{id}_buildGRCh38\\.tsv\\.gz' --out-dir <dir> --out <originals manifest>
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import re
import shutil
import subprocess
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from manifest_generation.acquisition_manifest import ACQUISITION_MANIFEST
from manifest_generation.connector_tsv import write_connector
from manifest_generation.source_inventory import atomic_write
from manifest_generation.source_metadata_table import load_source_metadata_table

ROOT_URL = "https://ftp.ebi.ac.uk/pub/databases/gwas/summary_statistics/"
COLUMNS = (
    "source_analysis_id", "status", "location", "bytes", "sha256", "source_url",
    "sidecar_location", "sidecar_url", "sidecar_bytes", "error",
)


def study_directory(accession: str) -> str:
    """EBI's directory of one study: ``GCST90032001-GCST90033000/GCST90032172/``."""
    digits = accession.removeprefix("GCST")
    first = (int(digits) - 1) // 1000 * 1000 + 1
    return f"GCST{first:0{len(digits)}d}-GCST{first + 999:0{len(digits)}d}/{accession}/"


def listed_file(md5sums: str, pattern: str, accession: str) -> tuple[str, str]:
    """The one ``(md5, name)`` in EBI's ``md5sum.txt`` whose whole name matches ``pattern``."""
    wanted = re.compile(pattern.replace("{id}", re.escape(accession)))
    found = [
        (md5, name) for md5, name in re.findall(r"^(\w{32})\s+\*?(?:\S*/)?(\S+)\s*$", md5sums, re.M)
        if wanted.fullmatch(name)
    ]
    if len(found) != 1:
        raise OSError(f"{len(found)} files in md5sum.txt match {wanted.pattern}")
    return found[0]


def _curl(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["curl", "-fsS", "--connect-timeout", "30", "--speed-limit", "2000", "--speed-time", "60", *arguments],
        capture_output=True, text=True,
    )


def _text(url: str, tries: int = 40) -> str:
    for attempt in range(tries):
        result = _curl(url)
        if result.returncode == 0 and result.stdout:
            return result.stdout
        if "error: 404" in result.stderr:
            break
        time.sleep(min(60, 5 * (attempt + 1)))
    raise OSError(f"{url}: {result.stderr.strip()[:200]}")


def _checksums(path: Path) -> tuple[str, str]:
    md5, sha256 = hashlib.md5(), hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(1 << 22):
            md5.update(block)
            sha256.update(block)
    return md5.hexdigest(), sha256.hexdigest()


def _fetch(url: str, destination: Path, md5: str, min_free_bytes: float, tries: int = 200) -> str:
    """Download ``url`` to ``destination`` unless it is there already; return its sha256."""
    if destination.is_file():
        found, sha256 = _checksums(destination)
        if found != md5:
            raise OSError(f"{destination} has md5 {found}, not EBI's {md5}; it was left as it is")
        return sha256
    partial = destination.with_name(destination.name + ".part")
    wrong = 0
    for attempt in range(tries):
        if shutil.disk_usage(destination.parent).free < min_free_bytes:
            raise OSError(f"less than {min_free_bytes / 1e9:.0f} GB free under {destination.parent}")
        result = _curl("-C", "-", "-o", str(partial), url)
        if "error: 404" in result.stderr:
            raise OSError(f"{url}: {result.stderr.strip()[:200]}")
        # 416 and curl's 33: nothing left to resume, so the part may be the whole file.
        complete = result.returncode in (0, 33) or "error: 416" in result.stderr
        if complete and partial.is_file():
            found, sha256 = _checksums(partial)
            if found == md5:
                partial.replace(destination)
                return sha256
            partial.unlink()
            wrong += 1
            if wrong == 3:
                raise OSError(f"{url}: three downloads did not have EBI's md5 {md5}")
        time.sleep(min(120, 5 * (attempt + 1)))
    raise OSError(f"{url}: {result.stderr.strip()[:200]}")


def _gzip_problem(path: Path) -> str:
    """Why a gzip file cannot be read to its end, or ``""``: EBI serves some truncated ones."""
    if path.suffix != ".gz":
        return ""
    try:
        with gzip.open(path, "rb") as fh:
            while fh.read(1 << 22):
                pass
    except (EOFError, OSError, zlib.error) as error:
        return str(error)
    return ""


def download(accession: str, pattern: str, subdirectory: str, out_dir: Path, min_free_bytes: float,
             md5sums: Path | None = None) -> dict[str, str]:
    """One study's row of the originals' Acquisition Manifest."""
    directory = study_directory(accession) + subdirectory
    row = dict.fromkeys(COLUMNS, "") | {"source_analysis_id": accession, "status": "data_failed"}
    try:
        listing = ((md5sums / directory / "md5sum.txt").read_text(encoding="utf-8") if md5sums
                   else _text(ROOT_URL + directory + "md5sum.txt"))
        md5, name = listed_file(listing, pattern, accession)
        url, destination = ROOT_URL + directory + name, out_dir / directory / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        sha256 = _fetch(url, destination, md5, min_free_bytes)
        problem = _gzip_problem(destination)
        if problem:
            raise OSError(f"{destination} is EBI's own file, by its md5, but does not decompress: {problem}")
        sidecar = destination.with_name(name + "-meta.yaml")
        if not sidecar.is_file():
            atomic_write(sidecar, _text(url + "-meta.yaml"))
    except (OSError, UnicodeDecodeError) as error:
        return row | {"error": " ".join(str(error).split())}
    return row | {
        "status": "ok", "location": str(destination), "bytes": str(destination.stat().st_size),
        "sha256": sha256, "source_url": url, "sidecar_location": str(sidecar),
        "sidecar_url": url + "-meta.yaml", "sidecar_bytes": str(sidecar.stat().st_size),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-metadata-table", required=True, type=Path)
    parser.add_argument("--store-key", required=True, action="append")
    parser.add_argument("--pattern", required=True, help="a regular expression for the file name, {id} its accession")
    parser.add_argument("--subdirectory", default="", help="read the file from here, such as harmonised/")
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--md5sums", type=Path, help="a copy of EBI's tree of md5sum.txt files, read in place of EBI's")
    parser.add_argument("--connections", type=int, default=3)
    parser.add_argument("--min-free-tb", type=float, default=2.0, help="stop fetching below this much free disk")
    args = parser.parse_args(argv)
    table = load_source_metadata_table(args.source_metadata_table).rows
    absent = sorted(set(args.store_key) - {row.get("store_key") for row in table})
    if absent:
        parser.error(f"no study in {args.source_metadata_table} has store_key {', '.join(absent)}")
    accessions = [row["source_analysis_id"] for row in table if row.get("store_key") in args.store_key]
    args.out_dir.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(args.connections) as pool:
        rows = list(pool.map(
            lambda accession: download(
                accession, args.pattern, args.subdirectory, args.out_dir, args.min_free_tb * 1e12, args.md5sums
            ),
            accessions,
        ))
    write_connector(args.out, ACQUISITION_MANIFEST, COLUMNS, rows)
    failed = [row for row in rows if row["status"] != "ok"]
    print(f"{len(rows) - len(failed)} of {len(rows)} studies downloaded and checked; manifest {args.out}")
    for row in failed:
        print(f"{row['source_analysis_id']}: {row['error']}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
