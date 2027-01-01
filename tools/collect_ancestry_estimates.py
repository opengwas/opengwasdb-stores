#!/usr/bin/env python3
"""Write `resources/annotations/ancestry/estimates.tsv` from the resolution records of Stores with no Ancestry sidecar (#424).

Takes the Stores to read. Each one's `release.yaml` names its `records_index` and that file's sha256, and the
index names one record per Analysis. A Store is refused when the index is not the file the bundle names, when an
admitted Analysis has no record or an unsound fit, or when the manifest holds an Assigned Ancestry other than the
record's. An empty one is no conflict: a multi-ancestry release leaves it empty by policy. Run it where the records are.
The index holds no checksum of the records themselves.

    pixi run --environment dev python3 tools/collect_ancestry_estimates.py OGS-00012 OGS-00013 ...
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

from analysis_catalog import ancestry_estimates
from ogstores import bundle as release_bundle

ROOT = Path(__file__).resolve().parent.parent


def rows(store_id: str, registry: Path) -> list[list[str]]:
    release = (registry / store_id / "release.yaml").read_text(encoding="utf-8")
    named = dict(re.findall(r"^ *(records_index|records_index_sha256): (\S+)$", release, re.MULTILINE))
    content = Path(named["records_index"]).read_bytes()
    if hashlib.sha256(content).hexdigest() != named["records_index_sha256"]:
        raise SystemExit(f"{store_id}: {named['records_index']} is not the file the bundle names")
    files = {entry["analysis_id"]: entry for entry in json.loads(content)["analyses"]}
    admitted = release_bundle.admitted_rows(release_bundle.load(store_id, registry_root=registry))
    found = []
    for row in admitted:
        analysis_id = row["analysis_id"]
        record = json.loads((Path(named["records_index"]).parent / files[analysis_id]["record_file"]).read_bytes())
        fit = record["ancestry"]
        if (record["analysis_id"], fit["gate_reason"]) != (analysis_id, files[analysis_id]["gate_reason"]):
            raise SystemExit(f"{store_id} {analysis_id}: its record is not the one the index lists")
        if fit["gate_reason"] not in ancestry_estimates.SOUND:
            raise SystemExit(f"{store_id} {analysis_id}: gate_reason is {fit['gate_reason']}")
        if row["assigned_ancestry"] not in ("", fit["assigned_ancestry"]):
            raise SystemExit(f"{store_id} {analysis_id}: the manifest's Assigned Ancestry is not its record's")
        cells = [f"{fit['superpop_composition'][group]:.4f}" for group in ancestry_estimates.GROUPS]
        ancestry_estimates.shares(dict(zip(ancestry_estimates.COLUMNS, cells)), f"{store_id} {analysis_id}")
        found.append([store_id, analysis_id, row["assigned_ancestry"], fit["gate_reason"], *cells])
    return sorted(found)


def main(store_ids: list[str]) -> int:
    if not store_ids:
        raise SystemExit("name every Store the table is to hold: it is written afresh")
    lines = [list(ancestry_estimates.ESTIMATES_COLUMNS)]
    for store_id in sorted(store_ids):
        lines += rows(store_id, ROOT / "stores")
    path = ancestry_estimates.directory(ROOT) / ancestry_estimates.ESTIMATES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join("\t".join(line) + "\n" for line in lines), encoding="utf-8")
    print(f"{len(lines) - 1} Analyses")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
