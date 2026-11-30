#!/usr/bin/env python3
"""Cache the pinned gnomAD v3.1.2 HGDP+1kGP GRCh38 genotype callset."""
from __future__ import annotations

import argparse, csv, gzip, json, re, subprocess
from pathlib import Path

from ld_registry.record import AUTOSOMES, SEX_CHROMOSOMES

BASE = "https://storage.googleapis.com/gcp-public-data--gnomad/release/3.1.2/vcf/genomes"
META = "gnomad.genomes.v3.1.2.hgdp_1kg_subset_sample_meta.tsv.bgz"
#: The cohort table with the sex columns (#519). A new name: the table written before it stays byte-identical for the
#: panels and repairs that read it, and a run that needs sex is pointed at this one. It is written only when X or Y is
#: asked for (`--chromosomes`); a run without them writes `COHORT_BASE`, as before.
COHORT = "cohort_populations.sexed.tsv"
COHORT_BASE = "cohort_populations.tsv"
#: What a run fetches unless told otherwise: the autosomes, as before. X and Y are opt-in; MT is not in the
#: per-chromosome VCFs (its source is gnomAD's sparse MatrixTable).
DEFAULT_CHROMOSOMES = list(AUTOSOMES)
#: plink2 `--update-sex` codes for gnomAD's `sex_karyotype`, the same rule as the engine's
#: `scripts/ld/make_sex_file.py` (`CODES`): XY is male (1), XX female (2), any other karyotype
#: (`X`, `XXY`, `XYY`, `ambiguous`) or none is unknown (0), which membership refuses for a kept sample.
SEX_CODES = {"XY": "1", "XX": "2"}


def sex_code(karyotype: str | None) -> str:
    return SEX_CODES.get(karyotype or "", "0")


def vcf_name(chrom: str) -> str:
    return f"gnomad.genomes.v3.1.2.hgdp_tgp.chr{chrom}.vcf.bgz"


def download(url: str, path: Path) -> None:
    """Resumable curl download; a verified .complete marker is the cache key."""
    marker = path.with_name(path.name + ".complete")
    if path.exists() and marker.exists(): return
    path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(["curl", "--fail", "--location", "--retry", "5", "--continue-at", "-",
                             "--output", str(path), url])
    # curl returns 33 when a prior run already downloaded the complete object
    # and the server rejects a range beginning exactly at EOF. Verification is
    # authoritative in either case.
    if result.returncode not in (0, 33): result.check_returncode()


def verify_vcf(path: Path) -> None:
    result = subprocess.run(["bcftools", "view", "--header-only", str(path)],
                            check=True, capture_output=True, text=True)
    header = result.stdout.lower()
    if "grch38" not in header and "grch_38" not in header:
        raise RuntimeError(f"{path} does not declare GRCh38")


def verify_index(path: Path, *, run=subprocess.run) -> None:
    """Exercise the tabix index without requiring optional record-count metadata."""
    match = re.search(r"\.chr([^.]+)\.vcf\.bgz$", path.name)
    if not match: raise RuntimeError(f"cannot derive chromosome from {path.name}")
    region = f"chr{match.group(1)}:1-1"
    run(["bcftools", "view", "--regions", region, "--no-header", "--output-type", "v", str(path)],
        check=True, stdout=subprocess.DEVNULL)


def cohort_name(chromosomes: list[str]) -> str:
    """The cohort table a run over `chromosomes` reads and writes: the sexed one when X or Y is among them."""
    return COHORT if set(chromosomes) & set(SEX_CHROMOSOMES) else COHORT_BASE


def write_marker(path: Path, text: str) -> None:
    """A `.complete` marker, written when absent or different: a rerun leaves an identical one (and its mtime) alone."""
    if path.exists() and path.read_text() == text: return
    path.write_text(text)


def labels(meta: Path, output: Path, sexed: bool = False) -> None:
    """The cohort table: main's five columns, or with `sexed` the karyotype and its plink sex code too (#519)."""
    marker = output.with_name(output.name + ".complete")
    # A sexed table written before sex was kept lacks the column, so it is not the cache.
    if output.exists() and marker.exists():
        with output.open() as cached:
            if not sexed or "sex_karyotype" in cached.readline(): return
    tmp = output.with_suffix(".tmp")
    columns = ["sample", "population", "project", "genetic_region", "high_quality"] + (["sex_karyotype", "sex"] if sexed else [])
    with gzip.open(meta, "rt") as source, tmp.open("w", newline="") as dest:
        reader = csv.DictReader(source, delimiter="\t")
        writer = csv.DictWriter(dest, fieldnames=columns, delimiter="\t")
        writer.writeheader()
        for row in reader:
            detail = json.loads(row["hgdp_tgp_meta"]) if row["hgdp_tgp_meta"] else {}
            karyotype = (json.loads(row["gnomad_sex_imputation"]) if row["gnomad_sex_imputation"] else {}).get("sex_karyotype", "")
            writer.writerow({"sample": row["s"], "population": detail.get("population", ""),
                             "project": detail.get("project", ""),
                             "genetic_region": detail.get("genetic_region", ""),
                             "high_quality": row["high_quality"],
                             **({"sex_karyotype": karyotype, "sex": sex_code(karyotype)} if sexed else {})})
    tmp.replace(output); write_marker(marker, "gnomAD-v3.1.2 metadata\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--chromosomes", nargs="+", default=DEFAULT_CHROMOSOMES,
                    help="Default: the autosomes, as before. X and Y run only when named, and then the sexed cohort table is written too")
    ap.add_argument("--metadata-only", action="store_true")
    args = ap.parse_args()
    meta = args.cache / META
    download(f"{BASE}/{META}", meta)
    # Reading the complete bgzip stream is the metadata integrity check.
    labels(meta, args.cache / COHORT_BASE)
    if cohort_name(args.chromosomes) == COHORT: labels(meta, args.cache / COHORT, sexed=True)
    write_marker(meta.with_name(meta.name + ".complete"), "gnomAD-v3.1.2 metadata\n")
    if args.metadata_only: return 0
    for chrom in args.chromosomes:
        name = vcf_name(chrom)
        vcf = args.cache / name
        download(f"{BASE}/{name}", vcf); download(f"{BASE}/{name}.tbi", Path(str(vcf) + ".tbi"))
        verify_vcf(vcf); verify_index(vcf)
        write_marker(vcf.with_name(vcf.name + ".complete"), "gnomAD-v3.1.2;GRCh38;indexed\n")
        write_marker(Path(str(vcf) + ".tbi.complete"), "gnomAD-v3.1.2 tabix index\n")
    return 0


if __name__ == "__main__": raise SystemExit(main())
