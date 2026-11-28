#!/usr/bin/env python3
"""Replace candidate EUR rows with boundaries from a production panel tree."""
from __future__ import annotations
import argparse, csv
from pathlib import Path

from chromosomes import chromosome_rank

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--candidate", type=Path, required=True,
                    help="Four-ancestry candidate TSV; non-EUR rows are retained")
    ap.add_argument("--production-eur", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    with args.candidate.open() as fh:
        table = list(csv.DictReader(fh, delimiter="\t"))
    rows = [r for r in table if r["ancestry"] != "EUR"]
    candidate_eur = [r for r in table if r["ancestry"] == "EUR"]
    eur = []
    for path in args.production_eur.glob("*/*.tsv"):
        try:
            start, end = map(int, path.stem.split("-"))
            chrom = path.parent.name
            chromosome_rank(chrom)         # refuses a label the engine's order has no place for (``foo``)
        except ValueError as exc: raise SystemExit(f"unexpected production block name: {path}") from exc
        eur.append({"chr": chrom, "start": str(start), "end": str(end), "ancestry": "EUR"})
    autosomal = [r for r in eur if r["chr"].isdigit()]
    if len(autosomal) != 1357: raise SystemExit(f"expected 1357 production EUR blocks, found {len(autosomal)}")
    # A chromosome the production tree lacks (X, Y, MT: #519) keeps the candidate's EUR rows.
    held = {r["chr"] for r in eur}
    rows.extend(r for r in candidate_eur if r["chr"] not in held)
    rows.extend(eur)
    rows.sort(key=lambda r: (r["ancestry"], chromosome_rank(r["chr"]), int(r["start"]), int(r["end"])))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    with tmp.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["chr","start","end","ancestry"], delimiter="\t")
        writer.writeheader(); writer.writerows(rows)
    tmp.replace(args.out)
    print(f"wrote {len(rows)} rows ({len(eur)} EUR) to {args.out}")
    return 0
if __name__ == "__main__": raise SystemExit(main())
