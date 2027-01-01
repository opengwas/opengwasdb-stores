#!/usr/bin/env python3
"""Give a tissue's GTEx BESD file set the standard errors GTEx published.

SMR works each SE out again from the beta and the P value when it writes a BESD file, so
strong signals hold SEs that are too large (``published_values`` says more). GTEx's own
all-pairs Parquet files, one a chromosome, hold the SE itself. They are on GRCh38, as the
file set is, and a ``variant_id`` such as ``chr22_15603514_C_T_b38`` names REF and ALT, so
nothing is lifted or guessed here.

The ``.esi`` of a file set made through R can hold a round position, 16,000,000 say, written
``1.6e+07`` and read back as 1. Its SNP name, ``1:16000000_A_G``, still has the position, so
each row's is taken from there; a row that differs in any other way fails the run. SMR also
left such a variant's associations out, as too far from their gene: they are put back.

Every association of the file set must have its row in the Parquet files, by gene, position
and alleles, with the same beta for the same allele and the same allele frequency: one that
does not fails the run. Only the SE, and such a position, are replaced; the ``.epi`` is
copied whole. A Parquet row that the file set lacks must have no usable SE,
or be of a variant whose position was put right.
``<out>.indel-references.tsv.gz`` names every indel's REF and ALT from its ``variant_id``,
in the form ``opengwasdb build-ragged-besd --indel-references`` reads, and
``<out>.published-values.yaml`` holds the inputs' sha256 and the counts. Nothing is
overwritten. Tissues are independent: run one process each.

Usage:
    python3 -m manifest_generation.providers.besd.gtex_values --source <BESD prefix> \\
        --published-pattern '/data/.../Liver.v10.allpairs.chr{}.parquet' --out <new prefix>
"""

from __future__ import annotations

import argparse
import gzip
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd
import pyarrow.compute as pc
import pyarrow.parquet as pq
import yaml

from manifest_generation.providers.besd.acquire import AcquisitionError, ChromosomeBesd, chromosome_names
from manifest_generation.providers.besd.published_values import write_besd
from manifest_generation.source_inventory import InventoryError, atomic_write, sha256_file

#: Both files hold a beta and a frequency as float32, and the ``.esi`` writes six figures.
BETA_MATCH = 1e-6
FREQUENCY_MATCH = 1e-5
#: GTEx worked a variant's frequency out again for each gene, so its last float32 digits vary.
FREQUENCY_ROUNDING = 1e-6
SE_CHANGED = 0.01
SUFFIXES = (".besd", ".esi", ".epi", ".indel-references.tsv.gz", ".published-values.yaml")


class GtexValuesError(InventoryError):
    """The file set and the published files are not the same results."""


def written_scientifically(position: int) -> bool:
    """Whether R writes ``position`` as ``1.6e+07``: where that is shorter than the digits."""
    digits = str(position).rstrip("0")
    return len(digits) + (len(digits) > 1) + len("e+07") < len(str(position))


def read_published(path: Path, chromosome: str) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    """The variants a Parquet file names, its rows' variant and gene numbers, and its values."""
    table = pq.read_table(path, columns=["gene_id", "variant_id", "af", "slope", "slope_se"])
    variant = pc.dictionary_encode(table["variant_id"]).combine_chunks()
    gene = pc.dictionary_encode(table["gene_id"]).combine_chunks()
    names = pd.Series(variant.dictionary.to_pylist())
    parts = names.str.split("_", expand=True)
    if parts.shape[1] != 5 or not ((parts[4] == "b38") & (parts[0] == f"chr{chromosome}")).all():
        raise GtexValuesError(f"{path}: a variant_id is not chr{chromosome}_position_ref_alt_b38")
    variants = pd.DataFrame({"position": parts[1].astype("i8"), "ref": parts[2], "alt": parts[3]})
    genes = np.array([name.split(".")[0] for name in gene.dictionary.to_pylist()], object)
    if len(set(genes)) != len(genes):
        raise GtexValuesError(f"{path}: two genes differ only in their version")
    values = {name: table[name].to_numpy() for name in ("af", "slope", "slope_se")}
    values["gene_names"] = genes
    values["has_se"] = np.isfinite(values["slope_se"]) & (values["slope_se"] > 0)
    if not np.isfinite(values["slope"][values["has_se"]]).all():
        raise GtexValuesError(f"{path}: a row has an SE and no slope")
    return variants, variant.indices.to_numpy().astype("i8"), gene.indices.to_numpy().astype("i8"), values


def place_variants(variants: pd.DataFrame, esi: pd.DataFrame, path: Path) -> tuple[np.ndarray, np.ndarray]:
    """Each variant's ``.esi`` row (-1: none), and whether that row's first allele is its ALT."""
    rows, alt_first = np.full(len(variants), -1), np.zeros(len(variants), bool)
    variants = variants.assign(number=np.arange(len(variants)))
    for first, second, is_alt in (("alt", "ref", True), ("ref", "alt", False)):
        found = variants.merge(esi, left_on=["position", first, second], right_on=["position", "a1", "a2"])
        number = found["number"].to_numpy()
        if found["number"].duplicated().any() or (rows[number] >= 0).any():
            raise GtexValuesError(f"{path}: a variant has two rows in the .esi")
        rows[number], alt_first[number] = found["row"], is_alt
    return rows, alt_first


def read_esi(path: Path, n_snps: int) -> tuple[pd.DataFrame, np.ndarray]:
    """The ``.esi``'s rows with the positions their names give, and which rows held another."""
    esi = pd.read_csv(
        path, sep="\t", header=None, usecols=[0, 1, 3, 4, 5, 6], keep_default_na=False, na_values={"frequency": ["NA"]},
        names=["chromosome", "name", "cm", "position", "a1", "a2", "frequency"],
        dtype={"chromosome": str, "name": str, "a1": "category", "a2": "category"},
    ).assign(row=np.arange(n_snps))
    named = esi["name"].str.extract(r"^(?:chr)?([^:]+):(\d+)_([^_]+)_([^_]+)$", expand=True)
    if named.isna().any(axis=None) or not (named[0] == esi["chromosome"]).all():
        raise GtexValuesError(f"{path}: a SNP name is not chromosome:position_a1_a2")
    position = named[1].astype("i8")
    wrong = (position != esi["position"]).to_numpy()
    for right, held, *alleles in zip(position[wrong], esi["position"][wrong], named[2][wrong], named[3][wrong], esi["a1"][wrong], esi["a2"][wrong]):
        if not written_scientifically(right) or int(str(right)[0]) != held or sorted(alleles[:2]) != sorted(alleles[2:]):
            raise GtexValuesError(f"{path}: a row at {held} is named for {right}")
    return esi.assign(position=position).drop(columns="name"), wrong


def write_esi(source: Path, out: Path, position: np.ndarray, wrong: np.ndarray) -> None:
    """``source`` with the ``wrong`` rows' positions put right."""
    with open(source, encoding="utf-8") as lines, open(out, "w", encoding="utf-8") as handle:
        for line, right, is_wrong in zip(lines, position.tolist(), wrong.tolist()):
            if is_wrong:
                fields = line.split("\t")
                fields[3] = str(right)
                line = "\t".join(fields)
            handle.write(line)


def correct(source: Path, published: str, chromosomes: Sequence[str], out: Path) -> dict[str, Any]:
    """Write the file set ``out``: ``source`` with GTEx's own SEs."""
    for suffix in SUFFIXES:
        if Path(f"{out}{suffix}").exists():
            raise GtexValuesError(f"{out}{suffix} exists: recorded inputs are not rewritten")
    part = ChromosomeBesd.open(source)
    esi, wrong = read_esi(Path(f"{source}.esi"), part.n_snps)
    if int(part.rows.max()) >= part.n_snps:
        raise GtexValuesError(f"{source}.besd: a SNP number is past the end of the .esi")
    probe_chromosome = pd.read_csv(f"{source}.epi", sep="\t", header=None, usecols=[0], dtype=str)[0].str.removeprefix("chr").to_numpy()
    number_of = {str(probe).split(".")[0]: number for number, probe in enumerate(part.probes)}
    if len(number_of) != len(part.probes):
        raise GtexValuesError(f"{source}.epi: two probes differ only in their version")
    unread = set(probe_chromosome) - set(chromosomes)
    if unread:
        raise GtexValuesError(f"{source}: probes on chromosome(s) {sorted(unread)}, which were not asked for")
    counts = dict.fromkeys(("associations", "put_back", "se_changed_over_1_percent", "of_those_too_large", "published",
                            "published_without_an_se"), 0)
    records, indels, found, compared, largest = [], [], [], 0, 0.0
    offsets = part.offsets.astype("i8")
    for chromosome in chromosomes:
        path = Path(published.format(chromosome))
        variants, variant, gene, values = read_published(path, chromosome)
        here = esi[esi["chromosome"] == chromosome].astype({"a1": str, "a2": str})
        row_of, alt_first = place_variants(variants, here, path)
        frequency = np.full(len(variants), np.nan)
        frequency[variant] = values["af"]
        numbers = np.array([number_of.get(name, -1) for name in values["gene_names"]])[gene]
        rows = row_of[variant]
        if not (np.abs(frequency[variant] - values["af"]) <= FREQUENCY_ROUNDING).all():
            raise GtexValuesError(f"{path}: a variant has no frequency, or more than one")
        has_se = values["has_se"]
        usable = has_se & (numbers >= 0) & (rows >= 0)
        lacking = has_se & ~usable
        if lacking.any():
            raise GtexValuesError(f"{path}: {int(lacking.sum())} row(s) with an SE are not in {source}")
        keys = numbers[usable] * part.n_snps + rows[usable]
        order = np.argsort(keys)
        keys = keys[order]
        if (np.diff(keys) == 0).any():
            raise GtexValuesError(f"{path}: a gene has a variant twice")
        sign = np.where(alt_first[variant[usable]], 1, -1)[order]
        slope, slope_se = values["slope"][usable][order], values["slope_se"][usable][order]
        probes = np.flatnonzero(probe_chromosome == chromosome)
        blocks = offsets[2 * probes + 1] - offsets[2 * probes]
        number = np.repeat(probes, blocks)
        place = np.arange(len(number)) - np.repeat(np.cumsum(blocks) - blocks, blocks) + np.repeat(offsets[2 * probes], blocks)
        row = np.asarray(part.rows[place]).astype("i8")
        key = number * part.n_snps + row
        se_place = place + np.repeat(blocks, blocks)
        if not (np.asarray(part.rows[se_place]) == row).all():
            raise GtexValuesError(f"{source}: a probe's betas and SEs are not of the same variants")
        if len(np.unique(key)) != len(key):
            raise GtexValuesError(f"{source}: a probe has a variant twice")
        at = np.minimum(np.searchsorted(keys, key), len(keys) - 1)
        if not (keys[at] == key).all():
            raise GtexValuesError(f"{source}: {int((keys[at] != key).sum())} association(s) on chromosome {chromosome} are not in {path}")
        extra = np.ones(len(keys), bool)
        extra[at] = False
        if not wrong[keys[extra] % part.n_snps].all():
            raise GtexValuesError(f"{path}: a row with an SE is not in {source}, and its variant's position was right")
        beta = np.asarray(part.values[place])
        if not (np.abs(beta - sign[at] * slope[at]) <= BETA_MATCH * np.maximum(1, np.abs(beta))).all():
            raise GtexValuesError(f"{source}: a beta on chromosome {chromosome} is not the published one")
        ratio = np.asarray(part.values[se_place]).astype("f8") / slope_se[at] - 1
        found.append(((keys // part.n_snps).astype("i4"), (keys % part.n_snps).astype("u4"), (sign * slope).astype("f4"), slope_se.astype("f4")))
        on = np.flatnonzero(row_of >= 0)
        of_first = np.where(alt_first[on], frequency[on], 1 - frequency[on])
        stored = esi["frequency"].to_numpy()[row_of[on]]
        if not (np.abs(of_first - stored) <= FREQUENCY_MATCH).all():
            raise GtexValuesError(f"{source}.esi: a frequency on chromosome {chromosome} is not the published one")
        long = variants.iloc[on][(variants["ref"].str.len() != variants["alt"].str.len()).to_numpy()[on]]
        indels.append(long.assign(chromosome=chromosome))
        largest = max(largest, float(np.abs(ratio).max(initial=0)))
        compared += len(key)
        counts["associations"] += len(keys)
        counts["put_back"] += int(extra.sum())
        counts["se_changed_over_1_percent"] += int((np.abs(ratio) > SE_CHANGED).sum())
        counts["of_those_too_large"] += int((ratio > SE_CHANGED).sum())
        counts["published"] += len(variant)
        counts["published_without_an_se"] += int((~np.isfinite(values["slope_se"])).sum())
        records.append({"chromosome": chromosome, "published": str(path), "published_sha256": sha256_file(path), "associations": len(keys)})
    if compared * 2 != len(part.values):
        raise GtexValuesError(f"{source}: {compared} associations compared of {len(part.values) // 2}")
    joined = [np.concatenate(column) for column in zip(*found)]
    order = np.argsort(joined[0], kind="stable")
    table = pd.concat(indels)[["chromosome", "position", "ref", "alt"]]
    with tempfile.TemporaryDirectory(prefix=f".{out.name}.", dir=out.parent) as held:
        # Written aside and moved when whole, the record last, so a run that fails leaves nothing.
        staged = Path(held) / out.name
        write_besd(staged, part, *(column[order] for column in joined))
        write_esi(Path(f"{source}.esi"), Path(f"{staged}.esi"), esi["position"].to_numpy(), wrong)
        with gzip.open(f"{staged}.indel-references.tsv.gz", "wt", compresslevel=6) as handle:
            table.to_csv(handle, sep="\t", index=False)
        document = {
            "written_by": f"manifest_generation.providers.besd.gtex_values sha256:{sha256_file(Path(__file__))}",
            "source": str(source), "source_besd_sha256": sha256_file(Path(f"{source}.besd")), "besd_sha256": sha256_file(Path(f"{staged}.besd")),
            "esi_sha256": sha256_file(Path(f"{staged}.esi")), "indel_references_sha256": sha256_file(Path(f"{staged}.indel-references.tsv.gz")),
            "indels_named": len(table), "positions_put_right": int(wrong.sum()),
            "totals": {**counts, "largest_se_change": round(largest, 4)}, "chromosomes": records,
        }
        atomic_write(Path(f"{staged}.published-values.yaml"), yaml.safe_dump(document, sort_keys=False, width=100))
        try:
            for suffix in SUFFIXES:
                Path(f"{staged}{suffix}").rename(f"{out}{suffix}")
        except OSError:
            for suffix in SUFFIXES:  # none of these was here when the run began
                Path(f"{out}{suffix}").unlink(missing_ok=True)
            raise
    return document["totals"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, type=Path, help="the tissue's BESD prefix")
    parser.add_argument("--published-pattern", required=True, help="its Parquet files, {} the chromosome")
    parser.add_argument("--chromosomes", default="1-22", help="e.g. 1-22,X")
    parser.add_argument("--out", required=True, type=Path, help="a prefix that does not exist yet")
    args = parser.parse_args(argv)
    if "{}" not in args.published_pattern:
        parser.error("--published-pattern needs {} for the chromosome")
    try:
        totals = correct(args.source, args.published_pattern, chromosome_names(args.chromosomes), args.out)
    except (InventoryError, AcquisitionError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"{args.out}: {totals}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
