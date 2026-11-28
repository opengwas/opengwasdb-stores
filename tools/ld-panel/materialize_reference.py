#!/usr/bin/env python3
"""Resume download conversion and materialize AFR/EAS/SAS panels at a reference root."""
from __future__ import annotations
import argparse, json, subprocess, sys, time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

VCF = "gnomad.genomes.v3.1.2.hgdp_tgp.chr{}.vcf.bgz"
#: What is converted: the autosomes, X and Y (#519). MT has no per-chromosome VCF; it comes from gnomAD's
#: sparse MatrixTable and is converted by its own step into `pgen/<ancestry>/chrMT`.
CHROMOSOMES = [str(i) for i in range(1, 23)] + ["X", "Y"]
#: A one-copy chromosome's MAC floor counts copies, so 10 of them is as rare as 50 on a diploid (ruling, #428).
HAPLOID_MAC = 10
HAPLOID = ("Y", "MT")
NEEDS_SEX = ("X", "Y")
#: The hg38 shorthand of plink2's `--split-par`, which also names the bounds `--merge-par` undoes.
SPLIT_BUILD = "hg38"


def chromosome_mac(chrom: str, mac: int) -> int:
    return min(mac, HAPLOID_MAC) if chrom in HAPLOID else mac


def keep_name(chrom: str, ancestry: str) -> str:
    """The keep file a chromosome is built from: Y from the ancestry's males alone, and MT from those
    with a chrM call (an LD Store has one sample axis; ADR 0109, owner rulings on #519)."""
    return {"Y": f"{ancestry}.males.keep", "MT": f"{ancestry}.mt.keep"}.get(chrom, f"{ancestry}.keep")

def conversion_command(plink2: Path, vcf: Path, keep: Path, out: Path, mac: int | None,
                       threads: int = 8, memory_mb: int = 32768, pass_only: bool = False,
                       sex: Path | None = None, complete_only: bool = False, x_par: bool = False) -> list[str]:
    """PLINK 2 conversion; ``mac=None`` keeps every biallelic site for a later floor, and
    ``pass_only`` drops records whose VCF FILTER is not PASS (#241). ``sex`` is a plink2
    ``--update-sex`` file, needed to code a male's one copy of X outside the PARs and Y (#519).
    ``x_par`` is for chrX: plink2 refuses a chrX VCF that holds PAR variants unless ``--split-par`` is
    given, so X is split here and its PARs are merged back onto X by ``merge_par_command`` (ADR 0109,
    D3: a PAR variant is kept on X with its X position). ``complete_only`` drops a variant with any
    missing call, which Y and MT build from."""
    return [str(plink2), "--vcf", str(vcf), "--keep", str(keep), "--nonfounders",
            *(["--update-sex", str(sex)] if sex is not None else []),
            *(["--split-par", SPLIT_BUILD] if x_par else []),
            *(["--geno", "0"] if complete_only else []),
            *(["--mac", str(mac)] if mac is not None else []), *(["--var-filter"] if pass_only else []),
            "--threads", str(threads), "--memory", str(memory_mb),
            "--max-alleles", "2",
            "--set-all-var-ids", "@:#:$r:$a", "--new-id-max-allele-len", "100", "truncate",
            "--make-pgen", "vzs", "pvar-cols=xheader", "--out", str(out)]


def _repack(plink2: Path, src: Path, out: Path, threads: int, memory_mb: int, *flags: str) -> list[str]:
    return [str(plink2), "--pfile", str(src), "vzs", *flags, "--threads", str(threads), "--memory", str(memory_mb),
            "--make-pgen", "vzs", "pvar-cols=xheader", "--out", str(out)]


def haploid_command(plink2: Path, src: Path, out: Path, threads: int, memory_mb: int) -> list[str]:
    """Set a male's heterozygous call outside the PARs missing, so the variant is dropped by its missingness
    and never refused by the block build (ADR 0109 section 13). Run while the PARs are still split off:
    afterwards the flag would take a male's PAR heterozygotes too."""
    return _repack(plink2, src, out, threads, memory_mb, "--set-invalid-haploid-missing")


def merge_par_command(plink2: Path, src: Path, out: Path, threads: int, memory_mb: int) -> list[str]:
    """Put the PARs back on chrX with their X positions (ADR 0109, D3)."""
    return _repack(plink2, src, out, threads, memory_mb, "--merge-par")


def male_het_calls(plink2: Path, split: Path, males: Path, work: Path) -> int:
    """The heterozygous calls of males outside the PARs in a still-split fileset (its chrX is the non-PAR
    part): what ``--set-invalid-haploid-missing`` will set missing. plink2 reports these as missing in its
    own counts, so they are counted from an allele-count export of the males."""
    prefix = work.with_name(work.name + ".x.count")
    subprocess.run([str(plink2), "--pfile", str(split), "vzs", "--chr", "X", "--keep", str(males), "--export", "A",
                    "--out", str(prefix)], check=True, capture_output=True)
    raw = Path(str(prefix) + ".raw")
    try:
        with raw.open() as fh:
            next(fh)
            return sum(1 for line in fh for call in line.rstrip("\n").split("\t")[6:] if call == "1")
    finally:
        for suffix in (".raw", ".log"): Path(str(prefix) + suffix).unlink(missing_ok=True)


def region_vcf_command(bcftools: Path, vcf: Path, region: str, samples: Path, out: Path) -> list[str]:
    """Index-driven extraction of one region and sample subset; absent samples fail."""
    return [str(bcftools), "view", "--regions", region, "--samples-file", str(samples),
            "--output-type", "z", "--output", str(out), str(vcf)]


def convert_chromosome(plink2: Path, vcf: Path, keep: Path, out: Path, mac: int | None, threads: int, memory_mb: int, *,
                       sex: Path | None = None, complete_only: bool = False, pass_only: bool = False,
                       x_par: bool = False, males: Path | None = None,
                       run: Callable[[Sequence[str]], object] = lambda cmd: subprocess.run(cmd, check=True)) -> int | None:
    """Convert one chromosome to a pfile at ``out``. X is split, its non-PAR male heterozygous calls are counted and
    set missing, and its PARs are merged back onto X; the count (``None`` for any other chromosome) is also written to
    ``<out>.haploid_het.json``. ``males`` is the ancestry's males-only keep file, which the count reads."""
    if not x_par:
        run(conversion_command(plink2, vcf, keep, out, mac, threads, memory_mb, pass_only=pass_only, sex=sex,
                               complete_only=complete_only))
        return None
    if sex is None or males is None: raise ValueError("chrX needs the sex file and the males' keep file")
    split, haploid = out.with_name(out.name + ".x1"), out.with_name(out.name + ".x2")
    run(conversion_command(plink2, vcf, keep, split, mac, threads, memory_mb, pass_only=pass_only, sex=sex,
                           complete_only=complete_only, x_par=True))
    count = male_het_calls(plink2, split, males, out)
    run(haploid_command(plink2, split, haploid, threads, memory_mb))
    run(merge_par_command(plink2, haploid, out, threads, memory_mb))
    Path(str(out) + ".haploid_het.json").write_text(json.dumps(
        {"male_non_par_het_calls_set_missing": count, "flag": "--set-invalid-haploid-missing"}, sort_keys=True) + "\n")
    for prefix in (split, haploid):
        for suffix in (".pgen", ".pvar.zst", ".psam"): Path(str(prefix) + suffix).unlink(missing_ok=True)
    return count


def convert_one(plink2: Path, vcf: Path, keep: Path, out: Path, mac: int,
                threads: int, memory_mb: int, sex: Path | None = None, complete_only: bool = False,
                x_par: bool = False, males: Path | None = None) -> str:
    complete = Path(str(out) + ".complete")
    if complete.exists(): return f"skip {out}"
    out.parent.mkdir(parents=True, exist_ok=True)
    count = convert_chromosome(plink2, vcf, keep, out, mac, threads, memory_mb, sex=sex, complete_only=complete_only,
                               x_par=x_par, males=males)
    for suffix in (".pgen", ".pvar.zst", ".psam"):
        if not Path(str(out) + suffix).exists(): raise RuntimeError(f"missing {out}{suffix}")
    complete.write_text(f"plink2 biallelic conversion; MAC >= {mac}\n" +
                        (f"male_non_par_het_calls_set_missing: {count}\n" if count is not None else ""))
    return f"built {out}"

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, required=True); ap.add_argument("--jobs", type=int, default=20,
                    help="Concurrent block eigendecompositions (memory-bound; default 20)")
    ap.add_argument("--poll-seconds", type=int, default=60)
    ap.add_argument("--mac", type=int, default=50); ap.add_argument("--ancestries", nargs="+", default=["AFR","EAS","SAS"])
    ap.add_argument("--pgen-jobs", type=int, default=4,
                    help="Concurrent ancestry/chromosome conversions (default 4)")
    ap.add_argument("--plink-threads", type=int, default=8); ap.add_argument("--plink-memory-mb", type=int, default=32768)
    ap.add_argument("--plink2", default="plink2", help="plink2 executable (default: resolved from PATH)")
    args = ap.parse_args(); source = args.root / "source"; pgen = args.root / "pgen"
    if min(args.jobs, args.pgen_jobs, args.plink_threads, args.plink_memory_mb) < 1:
        ap.error("job, thread, and memory settings must be >= 1")
    pgen.mkdir(parents=True, exist_ok=True)
    plink2 = args.plink2
    for ancestry in args.ancestries:
        for chrom in (c for c in CHROMOSOMES if c in NEEDS_SEX):
            needed = args.root / "members" / (f"{ancestry}.sex")
            if not needed.exists(): ap.error(f"chr{chrom} needs {needed} (membership writes it from the cohort's sex column)")
    pending = [(chrom, ancestry) for chrom in CHROMOSOMES for ancestry in args.ancestries
               if not Path(str(pgen / ancestry / f"chr{chrom}") + ".complete").exists()]
    running = {}
    with ThreadPoolExecutor(max_workers=args.pgen_jobs) as pool:
        while pending or running:
            for job in list(pending):
                if len(running) >= args.pgen_jobs: break
                chrom, ancestry = job; vcf = source / VCF.format(chrom)
                if not Path(str(vcf) + ".complete").exists(): continue
                out = pgen / ancestry / f"chr{chrom}"
                members = args.root / "members"
                future = pool.submit(convert_one, plink2, vcf, members / keep_name(chrom, ancestry), out,
                    chromosome_mac(chrom, args.mac), args.plink_threads, args.plink_memory_mb,
                    sex=members / f"{ancestry}.sex" if chrom in NEEDS_SEX else None, complete_only=chrom in HAPLOID,
                    x_par=chrom == "X", males=members / f"{ancestry}.males.keep" if chrom == "X" else None)
                running[future] = job; pending.remove(job)
            if not running:
                print(f"waiting for downloads ({len(pending)} conversions pending)", flush=True)
                time.sleep(args.poll_seconds); continue
            done, _ = wait(running, timeout=args.poll_seconds, return_when=FIRST_COMPLETED)
            for future in done:
                print(future.result(), flush=True); del running[future]
    runner = Path(__file__).with_name("run_panels.py")
    return subprocess.run([sys.executable, str(runner), "--genotype-root", str(pgen),
        "--reference-root", str(args.root / "panel"), "--regions", str(args.root / "ld_regions_hg38.tsv"),
        "--members", str(args.root / "members"), "--ancestries", *args.ancestries,
        "--mac", str(args.mac), "--jobs", str(args.jobs)]).returncode
if __name__ == "__main__": raise SystemExit(main())
