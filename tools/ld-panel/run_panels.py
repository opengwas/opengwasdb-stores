#!/usr/bin/env python3
"""Run block construction in a resumable, failure-isolated worker pool.

A run is not a success until the panel it built or finished is oriented the way
every consumer assumes: the last step gates each ancestry's EAF positively
against the UKB ancestry mixture (``orientation_gate``), so the inverted panel
#348 found cannot be produced and declared done again. The gate is part of the
run, not a flag an operator may leave out (#348).
"""
from __future__ import annotations

import argparse, csv, functools, json, subprocess, sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

# sample_blocks is the one sampling policy the gate, the repair and this script
# share; it is imported here so that is visible from the module that builds a
# panel, and so a test can assert the identity (#348).
from materialize_reference import HAPLOID
from scratch import sha256
from verify_block import ANCESTRY_REFERENCE, gate_panel, sample_blocks  # noqa: F401

DEFAULT_JOBS = 4  # memory-bound: each worker materialises one block
# Y and MT are the engine's conversion (`opengwasdb ld convert`): complete variants only, at the engine's MAC floor, over
# the samples it kept. Their blocks take that floor from the conversion's own record (`provenance.mac_min`), so nothing
# here restates or overrides the owner's rule. Each block's provenance records the floor, the zone (`ploidy`) and the
# conversion's drops (`conversion`).


@functools.cache
def keep_sha256(keep: Path) -> str:
    """A keep file's hash, taken once per run however many blocks are built from it."""
    return sha256(keep)


def conversion_of(source: Path, keep: Path) -> dict[str, object]:
    """The `provenance` of the conversion record of the Y or MT fileset at ``source``, which must have been converted
    from ``keep`` (compared by sha256: a fileset made from another keep, such as the related members' one, is refused)."""
    record = Path(f"{source}.conversion.json")
    if not record.exists(): raise SystemExit(f"{record} is missing: convert {source.name} with `opengwasdb ld convert` first")
    made = json.loads(record.read_text())
    if made["inputs"]["keep"] != keep_sha256(keep):
        raise SystemExit(f"{record.name} was converted from another keep than {keep} (sha256 {made['inputs']['keep'][:12]} vs "
                         f"{keep_sha256(keep)[:12]}): convert Y and MT from the keep this run builds from")
    return dict(made["provenance"])


def variant_floor(chrom: str, args: argparse.Namespace,
                  conversion: dict[str, object] | None = None) -> tuple[int | None, float | None, float | None]:
    """The (MAC, MAF, missingness ceiling) a chromosome's blocks are built under. Y and MT take their conversion's MAC
    floor and no missing call, whatever ``--maf`` says (owner rulings, #519 and #428); a MAF floor replaces the MAC floor
    on the autosomes and X, as before (#241)."""
    if chrom in HAPLOID:
        if conversion is None: raise ValueError(f"chromosome {chrom} takes its floor from its conversion record, and none was given")
        return int(conversion["mac_min"]), None, 0.0
    return (None, args.maf, args.max_missing) if args.maf is not None else (args.mac, None, args.max_missing)


def source_prefix(row: dict[str, str], genotype_root: Path) -> Path:
    ancestry_root = genotype_root / row["ancestry"]
    return (ancestry_root if ancestry_root.is_dir() else genotype_root) / f'chr{row["chr"]}'


def block_command(row: dict[str, str], genotype_root: Path, members: Path, reference_root: Path,
                  args: argparse.Namespace, script: Path) -> tuple[str, ...]:
    anc, chrom = row["ancestry"], row["chr"]
    base = reference_root / anc / chrom / f'{row["start"]}-{row["end"]}'
    source = source_prefix(row, genotype_root)
    mac, maf, missing = variant_floor(chrom, args, conversion_of(source, members / f"{anc}.keep") if chrom in HAPLOID else None)
    # Y and MT are built from the conversion's effective keep (the males and covered samples it kept), whose record
    # carries what it dropped; the other chromosomes from the ancestry's keep.
    keep = Path(f"{source}.keep") if chrom in HAPLOID else members / f"{anc}.keep"
    return (sys.executable, str(script), "--pfile", str(source),
            "--keep", str(keep), "--chrom", chrom, "--start", row["start"],
            "--end", row["end"], "--out", str(base),
            *(("--maf", str(maf)) if maf is not None else ("--mac", str(mac))),
            *(("--max-missing", str(missing)) if missing is not None else ()),
            "--cumvar", str(args.cumvar), "--min-k", str(args.min_k),
            *(("--conversion", f"{source}.conversion.json") if chrom in HAPLOID else ()))


def valid(base: Path) -> bool:
    try:
        p = json.loads(base.with_suffix(".provenance.json").read_text())
        return (base.with_suffix(".tsv").stat().st_size > 0 and
                base.with_suffix(".ldeig.npz").stat().st_size > 0 and
                p["n_variants_retained"] > 0 and p["components_retained"] > 0)
    except (OSError, ValueError, KeyError): return False


def built_from(base: Path, conversion: dict[str, object] | None) -> bool:
    """Whether a built Y or MT block was made from the fileset the current conversion record describes: its
    provenance's `conversion` (counts, keep and samples hashes) is that record's, so a reconversion, from another keep
    or other rules, makes every block built from the old one stale. Other chromosomes carry none."""
    if conversion is None: return True
    return json.loads(base.with_suffix(".provenance.json").read_text()).get("conversion") == conversion


def built_floor(base: Path) -> tuple[object, ...]:
    """The variant-inclusion rules a block was built under: (MAC, MAF, missingness)
    floor, ALID-collision rule, and whether its table names source records.
    Blocks predating #241 carry only a MAC floor."""
    p = json.loads(base.with_suffix(".provenance.json").read_text())
    with base.with_suffix(".tsv").open() as fh: header = fh.readline().rstrip("\n").split("\t")
    return (p.get("mac_threshold"), p.get("maf_threshold"), p.get("max_missing_rate"),
            p.get("alid_collision_rule"), "REF" in header and "ALT" in header)


def build(job: tuple[str, ...]) -> tuple[str, int, str]:
    label, *cmd = job
    result = subprocess.run(cmd, capture_output=True, text=True)
    return label, result.returncode, result.stderr.strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--genotype-root", type=Path, required=True,
                    help="Directory of chrN pfile prefixes named chrN")
    ap.add_argument("--reference-root", type=Path, required=True)
    ap.add_argument("--regions", type=Path, required=True); ap.add_argument("--members", type=Path, required=True)
    ap.add_argument("--ancestries", nargs="+", default=["AFR", "EAS", "SAS"])
    ap.add_argument("--jobs", type=int, default=DEFAULT_JOBS)
    floor = ap.add_mutually_exclusive_group()
    floor.add_argument("--mac", type=int, default=50)
    floor.add_argument("--maf", type=float, help="MAF floor over called individuals; replaces --mac on the autosomes and X (Y and MT keep MAC 10)")
    ap.add_argument("--max-missing", type=float, help="Drop variants with a larger share of individuals uncalled")
    ap.add_argument("--cumvar", type=float, default=.99); ap.add_argument("--min-k", type=int, default=250)
    ap.add_argument("--force", action="store_true", help="Rebuild blocks with valid existing outputs")
    ap.add_argument("--ancestry-reference", type=Path, default=ANCESTRY_REFERENCE,
                    help="UKB ancestry-mixture reference the orientation gate measures against")
    ap.add_argument("--orientation-blocks", type=int, default=5, help="Blocks the orientation gate samples")
    ap.add_argument("--min-orientation-matches", type=int, default=1000)
    args = ap.parse_args()
    if args.jobs < 1: ap.error("--jobs must be >= 1")
    script = Path(__file__).with_name("construct_block.py")
    jobs, stale = [], []
    with args.regions.open() as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            anc = row["ancestry"]
            if anc not in args.ancestries: continue
            base = args.reference_root / anc / row["chr"] / f'{row["start"]}-{row["end"]}'
            if valid(base) and not args.force:
                # what construct_block.py now builds: this chromosome's floor, the collision rule, source alleles
                conversion = conversion_of(source_prefix(row, args.genotype_root), args.members / f"{anc}.keep") \
                    if row["chr"] in HAPLOID else None
                mac, maf, missing = variant_floor(row["chr"], args, conversion)
                if built_floor(base) != (mac, maf, missing, "keep_highest_maf", True) or not built_from(base, conversion):
                    stale.append(f"{anc}/{row['chr']}/{base.name}")
                continue
            jobs.append((f"{anc}/{row['chr']}/{base.name}",
                         *block_command(row, args.genotype_root, args.members, args.reference_root, args, script)))
    if stale:
        ap.error(f"{len(stale)} built block(s) have a different variant floor or were built from another conversion (e.g. {stale[0]}); "
                 "rebuild them with --force or use another --reference-root")
    failures = args.reference_root / "failures.tsv"
    failures.parent.mkdir(parents=True, exist_ok=True)
    with failures.open("a") as log, ProcessPoolExecutor(max_workers=min(args.jobs, len(jobs)) or 1) as pool:
        futures = [pool.submit(build, job) for job in jobs]
        for future in as_completed(futures):
            label, code, error = future.result()
            if code: log.write(f"{label}\t{code}\t{error.replace(chr(10), ' ')}\n"); log.flush()
            print(f"{'FAILED' if code else 'built'} {label}", flush=True)
    # Last, and unconditionally: a panel that is not oriented correctly is not a
    # panel this run may call finished, and neither is one with nothing built to
    # gate -- an ancestry this run was asked for but produced no built block
    # ends it non-zero instead of passing silently (#348). A single failed
    # block among successful ones is still the per-block policy's business: it is
    # recorded in failures.tsv (as EAS's declared empty block is) and the gate
    # decides on what was built.
    for ancestry in args.ancestries:
        gate_panel(args.reference_root, ancestry, reference=args.ancestry_reference,
                   blocks=args.orientation_blocks, min_matches=args.min_orientation_matches,
                   require=valid)
    return 0


if __name__ == "__main__": raise SystemExit(main())
