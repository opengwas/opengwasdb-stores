#!/usr/bin/env python3
"""Write a BESD file set from the INTERVAL blood RNA study's own cis-QTL tables.

Tokolyi et al. 2025 (PMID 40038547; https://zenodo.org/records/10354433) publish one
tab-separated file a chromosome, an eQTL set by gene and an sQTL set by splicing event, and
a summary with a line for each of those phenotypes. Everything written here comes from
them: no other copy of the results is read. (A copy SMR wrote has SEs worked out again from
the P values, loses variants at round positions, and has one indel where two share a place.)

Positions are GRCh38's. The published ``effect_allele`` is the ``.esi``'s first allele, and
``af`` its frequency. It was the reference allele of the genotypes the study imputed, and with few
exceptions is GRCh38's, so ``<out>.indel-declared.tsv.gz`` names it as each indel's, beside the
study's own id for the variant; ``indel_directions`` checks each one. Two published
variants with the same place and alleles, one the other's reverse, are an insertion and a
deletion that an indel table cannot tell apart: both are left out and counted, as is a row with
no usable SE. A phenotype's position is its variants' less their published distance from it. An intron's
probe is its name as an Analysis id can spell it (``source_metadata_adapter.intron_probe``).

``<out>.published-values.yaml`` holds the inputs' sha256 and the counts. Nothing is
overwritten. Chromosomes are read in parallel, one process each.

Usage:
    python3 -m manifest_generation.providers.besd.interval_values --workers 8 \\
        --published-pattern '/data/.../INTERVAL_eQTL_nominal_chr{}.tsv' \\
        --summary /data/.../INTERVAL_eQTL_phenotype_summary.tsv --sample-size 4732 --out <new prefix>
"""

from __future__ import annotations

import argparse
import gzip
import io
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.csv as csv
import yaml

from manifest_generation.providers.besd.acquire import HEADER_WORDS, SPARSE_3, AcquisitionError, chromosome_names
from manifest_generation.providers.besd.source_metadata_adapter import intron_probe
from manifest_generation.source_inventory import InventoryError, atomic_write, sha256_file

#: ``af`` was worked out again for each phenotype, so its last float32 digits vary.
FREQUENCY_ROUNDING = 1e-6
SUFFIXES = (".besd", ".esi", ".epi", ".indel-declared.tsv.gz", ".published-values.yaml")
#: The distance column's name in the eQTL and the sQTL files.
DISTANCES = ("tss_distance", "splicemid_distance")
NAMES = ("phenotype_id", "chr", "effect_allele", "other_allele", "variant_id")


class IntervalValuesError(InventoryError):
    """The published files are not what this module reads."""


def read_published(path: Path) -> tuple[dict[str, np.ndarray], dict[str, tuple[np.ndarray, np.ndarray]]]:
    """A file's numbers, and its names as codes and the names they stand for."""
    with open(path, encoding="utf-8") as lines:
        header = lines.readline().rstrip("\n").split("\t")
    distance = [name for name in DISTANCES if name in header]
    if len(distance) != 1:
        raise IntervalValuesError(f"{path}: not one distance column of {DISTANCES}")
    kinds = {name: pa.dictionary(pa.int32(), pa.string()) for name in NAMES}
    kinds |= {"pos_b38": pa.int64(), distance[0]: pa.int64(), "af": pa.float64(), "slope": pa.float64(), "slope_se": pa.float64()}
    # A cell that is no number of its column's kind stops the read, naming it; an allele is never read as missing.
    table = csv.read_csv(path, parse_options=csv.ParseOptions(delimiter="\t"), convert_options=csv.ConvertOptions(
        include_columns=list(kinds), column_types=kinds, null_values=["", "NA", "NaN", "nan"], strings_can_be_null=False))
    numbers, names = {}, {}
    for name in kinds:
        column = table[name].unify_dictionaries().combine_chunks() if name in NAMES else table[name]
        if name in NAMES:
            column = column.chunk(0) if isinstance(column, pa.ChunkedArray) else column
            names[name] = column.indices.to_numpy().astype("i8"), np.array(column.dictionary.to_pylist(), object)
        elif name != "slope_se" and column.null_count:
            raise IntervalValuesError(f"{path}: {column.null_count} row(s) with no {name}")
        else:
            numbers["distance" if name == distance[0] else name] = column.to_numpy()
    return numbers, names


def number_variants(numbers: dict[str, np.ndarray], names: dict[str, tuple[np.ndarray, np.ndarray]]) -> tuple[np.ndarray, pd.DataFrame]:
    """Each row's variant, and the variants by position: alleles, frequency, and whether the reverse is there too."""
    alleles = np.unique(np.concatenate([names["effect_allele"][1], names["other_allele"][1]]).astype(str)).astype(object)
    (effect, effects), (other, others) = names["effect_allele"], names["other_allele"]
    effect = np.searchsorted(alleles.astype(str), effects.astype(str))[effect]
    other = np.searchsorted(alleles.astype(str), others.astype(str))[other]
    n = len(alleles)
    if int(numbers["pos_b38"].max()) * n * n >= 2**63 or int(numbers["pos_b38"].min()) < 1:
        raise IntervalValuesError("a position is out of range")
    keys, first, variant = np.unique((numbers["pos_b38"] * n + effect) * n + other, return_index=True, return_inverse=True)
    reverse = (numbers["pos_b38"][first] * n + other[first]) * n + effect[first]
    frequency = numbers["af"][first]
    if not (np.abs(frequency[variant] - numbers["af"]) <= FREQUENCY_ROUNDING).all():
        raise IntervalValuesError("a variant has two frequencies")
    if not ((numbers["af"] > 0) & (numbers["af"] < 1)).all():
        raise IntervalValuesError("a frequency is not between 0 and 1")
    ids, known_as = names["variant_id"]
    if not (ids[first][variant] == ids).all():
        raise IntervalValuesError("a variant has two ids")
    return variant, pd.DataFrame({
        "position": numbers["pos_b38"][first], "effect": alleles[effect[first]], "other": alleles[other[first]],
        "study_id": known_as[ids[first]], "frequency": frequency, "reversed": np.isin(reverse, keys),
    })


def convert(chromosome: str, *, published: str, held: Path) -> dict[str, Any]:
    """Write ``chromosome``'s blocks and ``.esi`` lines into ``held``; return its probes and counts."""
    path = Path(published.format(chromosome))
    numbers, names = read_published(path)
    if list(names["chr"][1]) != [chromosome]:
        raise IntervalValuesError(f"{path}: its rows are on chromosome(s) {list(names['chr'][1])}")
    try:
        variant, variants = number_variants(numbers, names)
    except IntervalValuesError as exc:
        raise IntervalValuesError(f"{path}: {exc}") from exc
    if not (variants["effect"] + variants["other"]).str.fullmatch("[ACGT]+").all() or (variants["effect"] == variants["other"]).any():
        raise IntervalValuesError(f"{path}: a variant's alleles are not two, in ACGT")
    probe, probes = names["phenotype_id"]
    place = np.zeros(len(probes), "i8")
    place[probe] = numbers["pos_b38"] - numbers["distance"]
    if not (place[probe] == numbers["pos_b38"] - numbers["distance"]).all():
        raise IntervalValuesError(f"{path}: a phenotype has two positions")
    with np.errstate(over="ignore"):  # as they are stored: one out of a float32's range is not finite, or is 0
        slope, slope_se = numbers["slope"].astype("<f4"), numbers["slope_se"].astype("<f4")
    has_se = np.isfinite(slope_se) & (slope_se > 0)
    pair = np.sort(probe * len(variants) + variant)
    if (pair[1:] == pair[:-1]).any():
        raise IntervalValuesError(f"{path}: a phenotype has a variant twice")
    kept_variant = ~variants["reversed"].to_numpy()
    kept = has_se & kept_variant[variant]
    if not np.isfinite(slope[kept]).all():
        raise IntervalValuesError(f"{path}: a row has an SE and no slope")
    # Probes by position and variants by position, each numbered from 0 on this chromosome.
    order = np.lexsort((probes.astype(str), place))
    rank = np.empty(len(order), "i8")
    rank[order] = np.arange(len(order))
    row_of = np.cumsum(kept_variant) - 1
    number, row = rank[probe[kept]], row_of[variant[kept]]
    by = np.argsort(number * len(variants) + row, kind="stable")
    number, row = number[by], row[by]
    counts = np.bincount(number, minlength=len(probes))
    if not counts.all():
        raise IntervalValuesError(f"{path}: phenotype {probes[order][counts == 0][0]} has no usable row")
    at = np.arange(len(number)) + np.repeat(np.cumsum(counts) - counts, counts)
    other = at + np.repeat(counts, counts)
    index, values = np.empty(2 * len(number), "<u4"), np.empty(2 * len(number), "<f4")
    index[at], index[other] = row, row
    values[at], values[other] = slope[kept][by], slope_se[kept][by]
    index.tofile(held / f"{chromosome}.index")
    values.tofile(held / f"{chromosome}.values")
    variants = variants[kept_variant].assign(chromosome=chromosome, cm=0)
    variants["name"] = chromosome + ":" + variants["position"].astype(str) + "_" + variants["effect"] + "_" + variants["other"]
    variants["frequency"] = variants["frequency"].map("{:.7g}".format)
    variants[["chromosome", "name", "cm", "position", "effect", "other", "frequency"]].to_csv(
        held / f"{chromosome}.esi", sep="\t", index=False, header=False)
    long = variants["effect"].str.len() != variants["other"].str.len()
    return {
        "probes": [(chromosome, name, at) for name, at in zip(probes[order], place[order].tolist())],
        "blocks": counts, "variants": len(variants), "indels": variants.loc[long, ["chromosome", "position", "effect", "other", "study_id"]],
        "record": {
            "chromosome": chromosome, "published": str(path), "published_sha256": sha256_file(path), "probes": len(probes),
            "variants": len(variants), "published_rows": len(has_se),
            "without_an_se": int((~has_se).sum()), "of_an_indel_and_its_reverse": int((has_se & ~kept).sum()), "associations": len(number),
        },
    }


def write_gzip(path: Path, table: pd.DataFrame) -> None:
    """``table`` at ``path``, the same bytes for the same rows: no time of writing in them."""
    with open(path, "xb") as raw, gzip.GzipFile("", "wb", compresslevel=6, fileobj=raw, mtime=0) as packed:
        with io.TextIOWrapper(packed, encoding="utf-8", newline="") as text:
            table.to_csv(text, sep="\t", index=False)


def read_labels(summary: Path) -> dict[str, str]:
    """Each phenotype's gene symbol, by the study's own summary."""
    table = pd.read_csv(summary, sep="\t", usecols=["phenotype_id", "gene_name"], dtype=str, keep_default_na=False)
    if table["phenotype_id"].duplicated().any():
        raise IntervalValuesError(f"{summary}: a phenotype is there twice")
    return dict(zip(table["phenotype_id"], table["gene_name"]))


def write(published: str, summary: Path, chromosomes: Sequence[str], sample_size: int, out: Path, *, workers: int = 1) -> dict[str, Any]:
    """Write the file set ``out`` and return its totals."""
    for suffix in SUFFIXES:
        if Path(f"{out}{suffix}").exists():
            raise IntervalValuesError(f"{out}{suffix} exists: recorded inputs are not rewritten")
    labels = read_labels(summary)
    with tempfile.TemporaryDirectory(prefix=f".{out.name}.", dir=out.parent) as name:
        # Written aside and moved when whole, the record last, so a run that fails leaves nothing.
        held = Path(name)
        staged = held / out.name
        with ProcessPoolExecutor(min(workers, len(chromosomes))) as pool:
            parts = list(pool.map(partial(convert, published=published, held=held), chromosomes))
        probes = [probe for part in parts for probe in part["probes"]]
        if len({probe for _, probe, _ in probes}) != len(probes):
            raise IntervalValuesError("a phenotype is on two chromosomes")
        if {probe for _, probe, _ in probes} != set(labels):
            raise IntervalValuesError(f"{summary} and the published files do not name the same phenotypes")
        blocks = np.concatenate([part["blocks"] for part in parts])
        offsets = np.concatenate([[0], np.cumsum(np.repeat(blocks, 2))])
        starts = np.concatenate([[0], np.cumsum([part["variants"] for part in parts])])
        header = np.full(HEADER_WORDS, -9, "<i4")
        header[:4] = SPARSE_3, sample_size, starts[-1], len(probes)
        with open(f"{staged}.besd", "xb") as besd, open(f"{staged}.esi", "xb") as esi:
            header.tofile(besd)
            offsets[-1:].astype("<u8").tofile(besd)
            offsets.astype("<u8").tofile(besd)
            for chromosome, start in zip(chromosomes, starts):
                (np.fromfile(held / f"{chromosome}.index", "<u4") + np.uint32(start)).tofile(besd)
            for chromosome in chromosomes:
                for suffix, handle in (("values", besd), ("esi", esi)):
                    with open(held / f"{chromosome}.{suffix}", "rb") as part:
                        shutil.copyfileobj(part, handle, 1 << 24)
        Path(f"{staged}.epi").write_text("".join(
            f"{chromosome}\t{intron_probe(probe)}\t0\t{position}\t{labels[probe] or 'NA'}\tNA\n" for chromosome, probe, position in probes), encoding="utf-8")
        indels = pd.concat([part["indels"] for part in parts]).set_axis(["chromosome", "position", "ref", "alt", "study_id"], axis=1)
        write_gzip(Path(f"{staged}.indel-declared.tsv.gz"), indels)
        records = [part["record"] for part in parts]
        document = {
            "written_by": f"manifest_generation.providers.besd.interval_values sha256:{sha256_file(Path(__file__))}",
            "summary": str(summary), "summary_sha256": sha256_file(summary), "sample_size": sample_size,
            **{f"{suffix.split('.')[1].replace('-', '_')}_sha256": sha256_file(Path(f"{staged}{suffix}")) for suffix in SUFFIXES[:-1]},
            "indels_declared": len(indels),
            "totals": {key: sum(record[key] for record in records)
                       for key in ("probes", "variants", "published_rows", "without_an_se", "of_an_indel_and_its_reverse", "associations")},
            "chromosomes": records,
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
    parser.add_argument("--published-pattern", required=True, help="the study's nominal files, {} the chromosome")
    parser.add_argument("--summary", required=True, type=Path, help="the study's phenotype summary")
    parser.add_argument("--chromosomes", default="1-22")
    parser.add_argument("--sample-size", required=True, type=int)
    parser.add_argument("--out", required=True, type=Path, help="a prefix that does not exist yet")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args(argv)
    if "{}" not in args.published_pattern:
        parser.error("--published-pattern needs {} for the chromosome")
    if args.sample_size < 1 or args.workers < 1:
        parser.error("--sample-size and --workers are whole numbers from 1")
    try:
        totals = write(args.published_pattern, args.summary, chromosome_names(args.chromosomes), args.sample_size, args.out, workers=args.workers)
    except (InventoryError, AcquisitionError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"{args.out}: {totals}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
