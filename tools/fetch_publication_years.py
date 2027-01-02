#!/usr/bin/env python3
"""Add the year of each publication the registry cites to `resources/annotations/years/publications.tsv` (#424).

Reads every bundle's `publication_pmid`, and asks PubMed (NCBI E-utilities) only for the IDs the table lacks.
The year is the one PubMed cites the paper by (`pubdate`), which can be later than the day it was first online.
With `--check` it asks for nothing, lists the missing IDs and exits 1 if there are any. Rows are never changed
or removed. An ID PubMed does not know, or gives no year for, is reported, and the tool exits 1.

    pixi run publication-years [--check]
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from analysis_catalog import years
from ogstores import record_files

ROOT = Path(__file__).resolve().parent.parent
ESUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
BATCH = 200


def cited(registry: Path) -> set[str]:
    """Every PubMed ID in a Release Manifest."""
    found = set()
    for folder in sorted(registry.glob("OGS-*")):
        path = record_files.stored(folder / "analyses.tsv")
        if not path.is_file():
            continue
        with record_files.open_text(path) as handle:
            for row in csv.DictReader(handle, delimiter="\t"):
                found.add((row.get("publication_pmid") or "").strip())
    return found - {""}


def ask(pmids: list[str]) -> dict[str, str]:
    """PubMed's publication year for each ID it has one for."""
    found = {}
    for start in range(0, len(pmids), BATCH):
        if start:
            time.sleep(0.5)  # NCBI allows three requests a second without a key.
        batch = pmids[start:start + BATCH]
        body = urllib.parse.urlencode({"db": "pubmed", "retmode": "json", "id": ",".join(batch)}).encode()
        with urllib.request.urlopen(ESUMMARY, data=body, timeout=60) as response:
            result = json.load(response)["result"]
        for pmid in batch:
            year = str(result.get(pmid, {}).get("pubdate", ""))[:4]
            if year.isdigit():
                found[pmid] = year
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="only list the IDs the table lacks")
    args = parser.parse_args()
    folder = years.directory(ROOT)
    path = folder / years.PUBLICATIONS_FILE
    missing = sorted(cited(ROOT / "stores") - set(years.load(folder).publications), key=int)
    if args.check:
        print(f"{len(missing)} publications have no year", *missing, sep="\n")
        return 1 if missing else 0
    found = ask(missing)
    rows = path.read_text(encoding="utf-8").splitlines()[1:] if path.exists() else []
    today = datetime.date.today().isoformat()
    rows += ["\t".join((pmid, year, "PubMed", today)) for pmid, year in found.items()]
    rows.sort(key=lambda row: int(row.split("\t")[0]))
    # Renamed into place, so an interrupted run never leaves part of the table.
    partial = path.with_suffix(".partial")
    partial.write_text("\n".join(["\t".join(years.PUBLICATIONS_COLUMNS), *rows]) + "\n", encoding="utf-8")
    os.replace(partial, path)
    years.load(folder)
    unknown = [pmid for pmid in missing if pmid not in found]
    print(f"added {len(found)} years; PubMed has none for {len(unknown)}", *unknown, sep="\n")
    return 1 if unknown else 0


if __name__ == "__main__":
    sys.exit(main())
