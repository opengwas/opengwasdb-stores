#!/usr/bin/env python3
"""Join acquired sample labels to the tracked population policy and write keep files."""
from __future__ import annotations
import argparse, csv, json
from pathlib import Path

from ld_registry.record import SEX_CHROMOSOMES

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cohort", type=Path, required=True); ap.add_argument("--mapping", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--panels", nargs="+", default=["AFR", "EAS", "SAS", "EUR"])
    ap.add_argument("--chromosomes", nargs="+", default=[],
                    help="The chromosomes the keeps are for. X or Y needs every kept sample's sex: the cohort table must carry "
                         "the sex column (acquisition writes it when X or Y is asked), and the per-ancestry sex file and males' keep "
                         "are written. Without them this writes what it always did")
    ap.add_argument("--samples", type=Path,
                    help="TSV allowlist with a sample column (and optionally pop, checked against the cohort)")
    args = ap.parse_args()
    needs_sex = bool(set(args.chromosomes) & set(SEX_CHROMOSOMES))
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
    # The lists are small. Validate them before creating any files so an
    # identical rerun also leaves the output directory's mtime alone.
    members: dict[str, list[str]] = {p: [] for p in args.panels}
    sexes: dict[str, list[tuple[str, str]]] = {p: [] for p in args.panels}
    seen: set[str] = set()
    allowed_seen: set[str] = set()
    with args.cohort.open() as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if needs_sex and "sex" not in (reader.fieldnames or []):
            raise SystemExit(f"{args.cohort} has no sex column: X and Y need cohort_populations.sexed.tsv "
                             "(acquire it with --chromosomes X Y)")
        for row in reader:
            pop = row["population"] or "synthetic_diploid_truth_sample"
            seen.add(pop)
            if pop not in policy:
                raise SystemExit(f"unmapped cohort population: {pop}")
            sample = row["sample"]
            if allow is not None:
                if sample not in allow:
                    continue
                if allow[sample] not in (None, pop):
                    raise SystemExit(f"{sample} is {pop} in the cohort, not {allow[sample]}")
                allowed_seen.add(sample)
            rule = policy[pop]
            if rule["status"] == "included" and row["high_quality"].lower() == "true":
                panel = rule["panel"]
                members[panel].append(sample)
                if needs_sex:
                    if row["sex"] not in ("1", "2"):
                        raise SystemExit(f"kept sample {sample} is {row.get('sex_karyotype') or 'unannotated'}, "
                                         "neither XX nor XY: X and Y need every kept sample's sex")
                    sexes[panel].append((sample, row["sex"]))
    missing = set(policy) - seen
    if missing: raise SystemExit(f"mapping contains populations absent from cohort: {sorted(missing)}")
    if allow is not None and set(allow) - allowed_seen:
        raise SystemExit(f"--samples lists samples absent from the cohort: {sorted(set(allow) - allowed_seen)}")
    # PLINK 2 needs #IID to distinguish a one-column keep from FID/IID.
    counts = {panel: len(samples) for panel, samples in members.items()}
    outputs = {args.out / f"{panel}.keep": "#IID\n" + "".join(f"{sample}\n" for sample in samples)
               for panel, samples in members.items()}
    outputs[args.out / "membership.json"] = json.dumps(counts, indent=2, sort_keys=True) + "\n"
    if needs_sex:
        for panel, kept in sexes.items():
            outputs[args.out / f"{panel}.sex"] = "#IID\tSEX\n" + "".join(f"{s}\t{c}\n" for s, c in kept)
            outputs[args.out / f"{panel}.males.keep"] = "#IID\n" + "".join(f"{s}\n" for s, c in kept if c == "1")
    changed = {path for path, text in outputs.items() if path.exists() and path.read_text() != text}
    if changed and needs_sex:
        names = sorted(path.name for path in changed)
        raise SystemExit(f"{names} already exist in {args.out} with other contents; membership never rewrites them "
                         "(write to a new --out)")
    args.out.mkdir(parents=True, exist_ok=True)
    for path, text in outputs.items():
        if path in changed:
            path.write_text(text)
        elif not path.exists():
            with path.open("x") as handle:
                handle.write(text)
    print(json.dumps(counts, sort_keys=True)); return 0
if __name__ == "__main__": raise SystemExit(main())
