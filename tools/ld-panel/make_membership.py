#!/usr/bin/env python3
"""Join acquired sample labels to the tracked population policy and write keep files."""
from __future__ import annotations
import argparse, csv, json
from pathlib import Path

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cohort", type=Path, required=True); ap.add_argument("--mapping", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--panels", nargs="+", default=["AFR", "EAS", "SAS", "EUR"])
    ap.add_argument("--samples", type=Path,
                    help="TSV allowlist with a sample column (and optionally pop, checked against the cohort)")
    ap.add_argument("--mt-uncovered", type=Path,
                    help="Samples with no chrM call at all: a stage-3 counts JSON (`samples_without_any_call`) or a "
                         "one-ID-per-line file. Writes <panel>.mt.keep, the keep minus them, and membership.mt.json "
                         "(owner ruling on #519); the autosomal keep is unchanged")
    args = ap.parse_args(); args.out.mkdir(parents=True, exist_ok=True)
    with args.mapping.open() as fh:
        policy_rows = list(csv.DictReader(fh, delimiter="\t"))
    policy = {r["population"]: r for r in policy_rows}
    if len(policy) != len(policy_rows): raise SystemExit("duplicate populations in mapping")
    outside = {r["panel"] for r in policy_rows if r["status"] == "included"} - set(args.panels)
    if outside: raise SystemExit(f"mapping includes panels outside --panels: {sorted(outside)}")
    allow = None
    if args.samples:
        with args.samples.open() as fh:
            allow_rows = list(csv.DictReader(fh, delimiter="\t"))
        allow = {r["sample"]: r.get("pop") for r in allow_rows}
        if len(allow) != len(allow_rows): raise SystemExit("duplicate samples in --samples")
    handles = {p: (args.out / f"{p}.keep.tmp").open("w") for p in args.panels}
    # PLINK 2 interprets an unheaded two-column file as FID/IID. VCF imports
    # assign FID=0, so writing sample/sample silently matches no individuals.
    # A #IID header makes this an unambiguous one-column IID list.
    for fh in handles.values(): fh.write("#IID\n")
    # X outside the PARs and Y need every kept sample's sex (#519, ADR 0109). Acquisition keeps gnomAD's
    # `sex_karyotype` and its plink code (`sex`: XY is 1, XX is 2, anything else 0); this reads that column
    # and does not map the karyotype again. A per-ancestry plink2 `--update-sex` file and, for Y, a males-only
    # keep file are written when the cohort table carries it. Materialisation refuses an ancestry without
    # the sex file, so a table written before #519 is acquired again, not built from.
    sexes = {p: [] for p in args.panels}; sex_known = False
    counts = {p: 0 for p in handles}; seen = set(); allowed_seen: set[str] = set()
    try:
        with args.cohort.open() as fh:
            reader = csv.DictReader(fh, delimiter="\t"); sex_known = "sex" in (reader.fieldnames or [])
            for row in reader:
                pop = row["population"] or "synthetic_diploid_truth_sample"; seen.add(pop)
                if pop not in policy: raise SystemExit(f"unmapped cohort population: {pop}")
                if allow is not None:
                    if row["sample"] not in allow: continue
                    if allow[row["sample"]] not in (None, pop):
                        raise SystemExit(f"{row['sample']} is {pop} in the cohort, not {allow[row['sample']]}")
                    allowed_seen.add(row["sample"])
                rule = policy[pop]
                if rule["status"] == "included" and row["high_quality"].lower() == "true":
                    if sex_known:
                        if row["sex"] not in ("1", "2"):
                            raise SystemExit(f"kept sample {row['sample']} is {row.get('sex_karyotype') or 'unannotated'}, "
                                             "neither XX nor XY: X and Y need every kept sample's sex")
                        sexes[rule["panel"]].append((row["sample"], row["sex"]))
                    handles[rule["panel"]].write(f'{row["sample"]}\n')
                    counts[rule["panel"]] += 1
    finally:
        for fh in handles.values(): fh.close()
    missing = set(policy) - seen
    if missing: raise SystemExit(f"mapping contains populations absent from cohort: {sorted(missing)}")
    if allow is not None and set(allow) - allowed_seen:
        raise SystemExit(f"--samples lists samples absent from the cohort: {sorted(set(allow) - allowed_seen)}")
    if sex_known:
        for panel, kept in sexes.items():
            (args.out / f"{panel}.sex").write_text("#IID\tSEX\n" + "".join(f"{s}\t{c}\n" for s, c in kept))
            (args.out / f"{panel}.males.keep").write_text("#IID\n" + "".join(f"{s}\n" for s, c in kept if c == "1"))
    if args.mt_uncovered is not None:
        raw = args.mt_uncovered.read_text()
        uncovered = set(json.loads(raw)["samples_without_any_call"] if raw.lstrip().startswith("{")
                        else [l.strip() for l in raw.splitlines() if l.strip() and not l.startswith("#")])
        kept = {p: [l for l in (args.out / f"{p}.keep.tmp").read_text().splitlines()[1:]] for p in handles}
        for panel, ids in kept.items():
            (args.out / f"{panel}.mt.keep").write_text("#IID\n" + "".join(f"{i}\n" for i in ids if i not in uncovered))
        mt = {p: sum(i not in uncovered for i in ids) for p, ids in kept.items()}
        (args.out / "membership.mt.json").write_text(json.dumps(
            {"MT": mt, "without_any_call": {p: len(ids) - mt[p] for p, ids in kept.items()},
             "uncovered_input": str(args.mt_uncovered), "uncovered_input_samples": len(uncovered)},
            indent=2, sort_keys=True) + "\n")
    for panel in handles: (args.out / f"{panel}.keep.tmp").replace(args.out / f"{panel}.keep")
    (args.out / "membership.json").write_text(json.dumps(counts, indent=2, sort_keys=True) + "\n")
    print(json.dumps(counts, sort_keys=True)); return 0
if __name__ == "__main__": raise SystemExit(main())
