#!/usr/bin/env python3
"""Give a per-chromosome BESD file set the betas and SEs its study published.

A BESD file made by SMR from text holds an SE worked out from the beta and the P value as
if z = beta / SE were normal. Where the study's P came from another test, a t-test say,
that SE is not the study's: it is right for weak associations and too large for strong
ones (up to 19% on one chromosome of Broadaway et al.'s liver eQTLs, up to 64% in GTEx
liver). Nothing in the file set shows it, so the values are taken from the published table.

The file set is on GRCh38 and the published table on GRCh37, one file a chromosome. Each
published variant is lifted here and matched to the ``.esi`` row at that position with the
same two alleles, complemented where the chain changes strand, and the same frequency: a
different one is another variant, which the file set's own lift put there, and the site is
refused, because the ``.esi`` frequency is stored in the Store. An association is then
found by its probe and that row. Its beta is the published one, for the ``.esi``'s first
allele, and its SE the published one. One with no published match is **left out**: either
its position could not be confirmed by this lift, or nothing vouches for its values. A
matched association whose two betas differ in size fails the run, because then the file
set and the table are not the same results.

The ``.esi`` is copied whole. A probe left with no association stays in the ``.epi``, for
``acquire`` to leave out and name. ``<out-dir>/sample-sizes.tsv`` holds each probe's
published N, for ``source_metadata_adapter --sample-size-table``; a probe with more than
one N fails the run. Published rows of other genes, or of none, are counted and not read. ``<out-dir>/published-values.yaml`` holds every input's sha256 and the
counts, among them the SEs that were more than 1% out. Chromosomes are read in parallel,
one process each. Nothing is overwritten.

**Memory.** A worker holds its chromosome's published table and its associations. Measured
on Broadaway et al., whose largest chromosome has 9.9 million: 3.0 GB and 21 s.
It grows with the associations of one chromosome, so set ``--workers`` by the largest.

Usage:
    python3 -m manifest_generation.providers.besd.published_values \\
        --source-pattern '/data/.../Liver-chr{}' --chromosomes 1-22 \\
        --published-pattern '/data/.../chr{}_marginal_summary_results.tsv' \\
        --chain-file <hg19ToHg38 chain> --out-dir <new directory> --workers 8
"""

from __future__ import annotations

import argparse
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd
import yaml
from pyliftover import LiftOver

from manifest_generation.providers.besd.acquire import (
    HEADER_WORDS,
    SPARSE_3,
    AcquisitionError,
    ChromosomeBesd,
    chromosome_names,
)
from manifest_generation.source_inventory import InventoryError, atomic_write, sha256_file

#: The published table's columns: variant, effect, and the gene and its sample size.
PUBLISHED = {
    "POS": "position", "NEA": "other", "EA": "effect", "EAF": "frequency", "Beta": "beta", "SE": "se", "N": "n", "ENSG": "probe",
}
VARIANT = ["position", "other", "effect"]
#: Both files round a beta to about six figures.
BETA_MATCH = 1e-3
#: And a frequency to four places.
FREQUENCY_MATCH = 1e-3
SE_CHANGED = 0.01
_COMPLEMENT = str.maketrans("ACGT", "TGCA")


class PublishedValuesError(InventoryError):
    """The file set and the published table cannot be put together."""


def lift_variants(variants: pd.DataFrame, chromosome: str, chain: LiftOver) -> pd.DataFrame:
    """``variants`` with ``lifted`` (0: none), ``first`` and ``second`` in order, and the first allele's ``sign``."""
    places = {}
    for position in variants["position"].unique():
        found = chain.convert_coordinate(f"chr{chromosome}", int(position) - 1)
        if found and len(found) == 1 and found[0][0] == f"chr{chromosome}":
            places[position] = (found[0][1] + 1, found[0][2])
    lifted, first, second, sign = [], [], [], []
    for position, other, effect in variants[VARIANT].itertuples(index=False):
        place, strand = places.get(position, (0, "+"))
        if strand == "-":
            other, effect = other.translate(_COMPLEMENT), effect.translate(_COMPLEMENT)
            place = place if len(other) == len(effect) == 1 else 0  # an indel's anchor is at its other end
        lifted.append(place)
        first.append(min(other, effect))
        second.append(max(other, effect))
        sign.append(1 if effect == first[-1] else -1)
    return variants.assign(lifted=lifted, first=first, second=second, sign=sign)


def match(
    part: ChromosomeBesd, published: pd.DataFrame, chromosome: str, chain: LiftOver
) -> tuple[pd.DataFrame, int]:
    """``published``'s rows that are in ``part``, and how many sites hold another variant's frequency.

    A row has its ``key`` (probe number x SNPs + SNP row), ``beta`` and ``se``.
    """
    esi = pd.read_csv(
        f"{part.prefix}.esi", sep="\t", header=None, usecols=[3, 4, 5, 6], names=["lifted", "a1", "a2", "esi_frequency"],
        dtype={"a1": str, "a2": str}, keep_default_na=False, na_values={"esi_frequency": ["NA"]},
    )
    if len(esi) != part.n_snps:
        raise PublishedValuesError(f"{part.prefix}.esi: {len(esi)} rows read, not {part.n_snps}")
    forward = (esi["a1"] <= esi["a2"]).to_numpy()
    esi = pd.DataFrame({
        "lifted": esi["lifted"], "first": esi["a1"].where(forward, esi["a2"]),
        "second": esi["a2"].where(forward, esi["a1"]), "row": np.arange(len(esi)), "turn": np.where(forward, 1, -1),
        "esi_frequency": esi["esi_frequency"],
    })
    site = ["lifted", "first", "second"]
    frequencies = published.groupby(VARIANT)["frequency"].agg(["min", "max"]).reset_index()
    if (frequencies["max"] - frequencies["min"] > FREQUENCY_MATCH).any():
        raise PublishedValuesError(f"{part.prefix}: a published variant has more than one frequency")
    variants = lift_variants(frequencies.rename(columns={"min": "frequency"}), chromosome, chain)
    variants = variants[variants["lifted"] > 0]
    # Two variants at one site cannot be told apart there, in either file.
    variants = variants.drop_duplicates(site, keep=False).merge(esi.drop_duplicates(site, keep=False), on=site)
    first_allele = np.where(variants["sign"] * variants["turn"] > 0, variants["frequency"], 1 - variants["frequency"])
    # Two variants with no .esi frequency to tell them apart still have their betas compared.
    other = (variants["esi_frequency"] - first_allele).abs() > FREQUENCY_MATCH
    refused, variants = int(other.sum()), variants[~other].drop(columns=["frequency"])
    probes = pd.DataFrame({"probe": part.probes, "number": np.arange(len(part.probes))})
    rows = published.merge(probes, on="probe").merge(variants, on=VARIANT)
    found = pd.DataFrame({
        "key": rows["number"].to_numpy("i8") * part.n_snps + rows["row"].to_numpy("i8"),
        "beta": rows["beta"] * rows["sign"] * rows["turn"], "se": rows["se"],
    }).sort_values("key", ignore_index=True)
    return found, refused


def published_sample_sizes(published: pd.DataFrame, path: Path) -> pd.Series:
    """Each probe's one N."""
    sizes = published.groupby("probe")["n"].agg(["min", "max"])
    mixed = sizes.index[sizes["min"] != sizes["max"]]
    if len(mixed):
        raise PublishedValuesError(f"{path}: {len(mixed)} probe(s) with more than one N, such as {mixed[0]}")
    return sizes["max"]


def correct(chromosome: str, *, source: str, published: str, chain_file: Path, out_dir: Path) -> dict[str, Any]:
    """Write one chromosome's file set with its published values; return its probes' N and its counts."""
    prefix, table_path = Path(source.format(chromosome)), Path(published.format(chromosome))
    part = ChromosomeBesd.open(prefix)
    table = pd.read_csv(
        table_path, sep="\t", usecols=list(PUBLISHED), keep_default_na=False,
        dtype={"NEA": str, "EA": str, "ENSG": str, "EAF": float, "Beta": float, "SE": float, "N": int, "POS": int},
    ).rename(columns=PUBLISHED)
    # A gene the file set does not hold, or the study gave no Ensembl id, is not an Analysis here.
    n_published, table = len(table), table[table["probe"].isin(part.probes)]
    if table.duplicated(["probe", *VARIANT]).any():
        raise PublishedValuesError(f"{table_path}: a probe has a variant twice")
    if not (np.isfinite(table["beta"]).all() and np.isfinite(table["se"]).all() and (table["se"] > 0).all()):
        raise PublishedValuesError(f"{table_path}: a beta or SE is not a usable number")
    sizes = published_sample_sizes(table, table_path)
    unknown = [probe for probe in part.probes if probe not in sizes.index]
    if unknown:
        raise PublishedValuesError(f"{table_path} has no {unknown[0]}, a probe of {prefix} ({len(unknown)} in all)")
    found, refused = match(part, table, chromosome, LiftOver(str(chain_file)))

    blocks = np.diff(part.offsets.astype("i8"))[::2]
    numbers = np.repeat(np.arange(len(part.probes)), blocks)
    first = np.repeat(part.offsets[:-1:2].astype("i8"), blocks)
    place = np.arange(len(numbers)) - np.repeat(np.cumsum(blocks) - blocks, blocks) + first
    rows = np.asarray(part.rows)[place].astype("i8")
    beta, se = np.asarray(part.values)[place], np.asarray(part.values)[place + np.repeat(blocks, blocks)]
    key = numbers * part.n_snps + rows
    keys = found["key"].to_numpy()
    if not len(keys):
        raise PublishedValuesError(f"{prefix}: none of its associations is in {table_path}")
    at = np.minimum(np.searchsorted(keys, key), len(keys) - 1)
    kept = keys[at] == key
    at = at[kept]
    new_beta, new_se = found["beta"].to_numpy()[at], found["se"].to_numpy()[at]
    differs = np.abs(np.abs(new_beta) - np.abs(beta[kept])) > BETA_MATCH
    if differs.any():
        raise PublishedValuesError(f"{prefix}: {int(differs.sum())} matched beta(s) differ in size from {table_path}")
    write_besd(out_dir / prefix.name, part, numbers[kept], rows[kept], new_beta, new_se)
    ratio = np.abs(se[kept] / new_se - 1)
    return {
        "sample_sizes": {probe: int(sizes[probe]) for probe in part.probes},
        "record": {
            "chromosome": chromosome, "prefix": str(prefix), "besd_sha256": sha256_file(Path(f"{prefix}.besd")),
            "published": str(table_path), "published_sha256": sha256_file(table_path),
            "associations": len(key), "kept": int(kept.sum()), "left_out": int((~kept).sum()), "sites_with_another_variant": refused,
            "published_associations": n_published, "published_of_these_probes": len(table), "se_changed_over_1_percent": int((ratio > SE_CHANGED).sum()),
            "of_those_too_large": int((se[kept] / new_se - 1 > SE_CHANGED).sum()),
            "largest_se_change": round(float(ratio.max(initial=0)), 4),
            "signs_changed": int((np.sign(new_beta) * np.sign(beta[kept]) < 0).sum()),
        },
    }


def write_besd(
    out: Path, part: ChromosomeBesd, numbers: np.ndarray, rows: np.ndarray, beta: np.ndarray, se: np.ndarray
) -> None:
    """The SPARSE_FILE_TYPE_3 file set of these associations, with ``part``'s probes and SNPs."""
    counts = np.bincount(numbers, minlength=len(part.probes))
    offsets = np.concatenate([[0], np.cumsum(np.repeat(counts, 2))])
    starts = np.repeat(offsets[:-1:2], counts)
    place = starts + np.arange(len(numbers)) - np.repeat(np.cumsum(counts) - counts, counts)
    other = place + np.repeat(counts, counts)
    index, values = np.empty(2 * len(numbers), "<u4"), np.empty(2 * len(numbers), "<f4")
    index[place], index[other], values[place], values[other] = rows, rows, beta, se
    header = np.full(HEADER_WORDS, -9, "<i4")
    header[:4] = SPARSE_3, part.sample_size, part.n_snps, len(part.probes)
    with open(f"{out}.besd", "xb") as handle:
        header.tofile(handle)
        np.array([len(values)], "<u8").tofile(handle)
        offsets.astype("<u8").tofile(handle)
        index.tofile(handle)
        values.tofile(handle)
    for suffix in (".epi", ".esi"):
        shutil.copyfile(f"{part.prefix}{suffix}", f"{out}{suffix}")


def write(
    source: str, published: str, chromosomes: Sequence[str], chain_file: Path, out_dir: Path, *, workers: int = 1
) -> dict[str, Any]:
    """Write every chromosome's file set, the sample sizes and the record into the new directory ``out_dir``."""
    out_dir = Path(out_dir)
    if out_dir.exists():
        raise PublishedValuesError(f"{out_dir} exists: recorded inputs are not rewritten")
    out_dir.mkdir(parents=True)
    one = partial(correct, source=source, published=published, chain_file=chain_file, out_dir=out_dir)
    with ProcessPoolExecutor(min(workers, len(chromosomes))) as pool:
        done = list(pool.map(one, chromosomes))
    lines = [f"{probe}\t{n}" for found in done for probe, n in found["sample_sizes"].items()]
    atomic_write(out_dir / "sample-sizes.tsv", "\n".join(["source_probe_id\tsample_size", *lines]) + "\n")
    records = [found["record"] for found in done]
    summed = ("associations", "kept", "left_out", "sites_with_another_variant", "published_associations", "published_of_these_probes",
              "se_changed_over_1_percent", "of_those_too_large", "signs_changed")
    document = {
        "written_by": f"manifest_generation.providers.besd.published_values sha256:{sha256_file(Path(__file__))}",
        "chain_file": str(chain_file), "chain_sha256": sha256_file(Path(chain_file)),
        "sample_sizes_sha256": sha256_file(out_dir / "sample-sizes.tsv"),
        "totals": {
            **{name: sum(record[name] for record in records) for name in summed},
            "largest_se_change": max(record["largest_se_change"] for record in records),
        },
        "chromosomes": records,
    }
    atomic_write(out_dir / "published-values.yaml", yaml.safe_dump(document, sort_keys=False, width=100))
    return document["totals"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-pattern", required=True, help="the GRCh38 BESD prefixes, {} the chromosome")
    parser.add_argument("--published-pattern", required=True, help="the GRCh37 published tables, {} the chromosome")
    parser.add_argument("--chromosomes", default="1-22", help="e.g. 1-22,X")
    parser.add_argument("--chain-file", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path, help="a directory that does not exist yet")
    parser.add_argument("--workers", type=int, default=1, help="each holds one chromosome: see Memory")
    args = parser.parse_args(argv)
    if "{}" not in args.source_pattern or "{}" not in args.published_pattern:
        parser.error("both patterns need {} for the chromosome")
    try:
        totals = write(
            args.source_pattern, args.published_pattern, chromosome_names(args.chromosomes), args.chain_file,
            args.out_dir, workers=args.workers,
        )
    except (InventoryError, AcquisitionError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"{args.out_dir}: {totals}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
