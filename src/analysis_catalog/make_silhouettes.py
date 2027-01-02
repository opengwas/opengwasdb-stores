"""`pixi run silhouettes`: read what the Analysis Catalog draws from each built Store (#424).

    pixi run silhouettes [--registry stores] [--artifact-root PATH] [--store OGS-00011 ...]

Writes `<artifact-root>/catalog/silhouettes/<store_id>.npz` (`analysis_catalog.silhouettes`) for every
registered Store that has none for the release on disk, and leaves the others alone. Run it before
`pixi run catalog`. It reads two arrays of the loosest Top-Hit tier and the clumps of the strictest, never
an association plane but one, the Z that counts the observed associations, which is most of the time it takes.
A Store that covers only cis regions gets the counts and no silhouette: it would be one bar.

For a Reference-Completed Store it also writes `<store_id>.imputation.npz` (`analysis_catalog.imputation`), from
the `r2_pred` plane, and for one that covers the genome `<store_id>.coverage.npz` (`analysis_catalog.coverage`), from
both planes, on the same terms: each file is made when it is missing or out of date. The coverage is read first, and
the others take its counts of Z and of the scores, so each plane is read once. It writes nothing else.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import functools
import io
import json
import multiprocessing
import os
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from types import ModuleType

import numpy as np
import zarr
from ogquery.hybrid import dense_component_path, dense_to_shared_path
from ogquery.stats import log10_p_two_sided, z_critical
from ogquery.top_hits import index_group, threshold_key

from analysis_catalog import coverage, imputation, publish, silhouettes
from analysis_catalog.build import registered_store_ids
from analysis_catalog.errors import CatalogError
from ogstores import paths

BAND_ROWS = 1 << 23
#: Cells from which a Dense `r2_pred` plane is worth starting processes for.
LARGE_PLANE = 1 << 30
#: The first format read here. Registered Stores before it are trials, which no Catalog lists.
OLDEST = "0.4.0"
#: The Z code of an association the Store does not hold (store-format §6).
MISSING_Z = -32768
#: Why a file of each kind may not be made.
NOT_MADE = {coverage: "it does not cover the genome", silhouettes: "nothing to draw", imputation: "nothing was imputed"}
#: Variants the silhouette does not draw (Y, MT) fall in this slice, which is dropped.
OFF = silhouettes.N_BINS


def _older(format_version: str) -> bool:
    return [int(n) for n in format_version.split(".")] < [int(n) for n in OLDEST.split(".")]


def variant_bins(store: Path) -> np.ndarray:
    """Each variant's slice, from the Store's position sidecar."""
    positions = np.load(store / "variant_position.npy", mmap_mode="r")
    names = [name.decode() for name in np.load(store / "variant_position_chromosomes.npy").tolist()]
    offsets = np.load(store / "variant_position_chromosome_offsets.npy").astype(np.int64)
    starts = dict(zip(silhouettes.BINS_OF, np.cumsum([0, *silhouettes.BINS_OF.values()]).tolist()))
    bins = np.full(len(positions), OFF, dtype=np.uint16)
    for name, first, last in zip(names, offsets[:-1], offsets[1:]):
        if name in starts and last > first:
            within = (np.asarray(positions[first:last], dtype=np.int64) - 1) // silhouettes.BIN_BP
            if within.min() < 0 or within.max() >= silhouettes.BINS_OF[name]:
                raise CatalogError(f"{store}: a variant lies outside {silhouettes.ASSEMBLY} chromosome {name}")
            bins[first:last] = starts[name] + within
    return bins


def _components(store: Path, layout: str) -> Iterator[tuple[Path, np.ndarray | None]]:
    """Each component with a Top-Hit Index, and its rows' places on the Store's axis where they differ."""
    yield store, None
    if layout == "hybrid":
        yield dense_component_path(store), np.load(dense_to_shared_path(store))


def strongest(store: Path, layout: str, hits: np.ndarray, workers: int) -> np.ndarray:
    """The largest |z| of each Analysis's Top Hits in each slice, 0 with none. `hits` is how many each has."""
    n_analyses, unread = len(hits), hits.copy()
    bins = variant_bins(store)
    cut = z_critical(silhouettes.THRESHOLD) - 1e-4  # the tier holds z as float32
    found = np.zeros((n_analyses, OFF + 1), dtype=np.float32)
    for component, to_shared in _components(store, layout):
        tier = index_group(zarr.open_group(component / "data.zarr", mode="r"))[
            threshold_key(silhouettes.THRESHOLD)]
        offsets = tier["analysis_offsets"][:].astype(np.int64)
        if len(offsets) != n_analyses + 1:
            raise CatalogError(f"{component}: its Top-Hit tier holds {len(offsets) - 1} Analyses, not {n_analyses}")
        if not offsets[-1] == tier["variant_index"].shape[0] == tier["z"].shape[0]:
            raise CatalogError(f"{component}: its Top-Hit tier holds rows that its offsets do not count")
        unread -= np.diff(offsets)
        # Bands of whole Analyses, so no two workers write one row.
        cuts = np.unique(np.searchsorted(offsets, np.arange(0, offsets[-1] + BAND_ROWS, BAND_ROWS)).clip(0, n_analyses))

        def band(first: int, last: int) -> None:
            rows = slice(int(offsets[first]), int(offsets[last]))
            if rows.start == rows.stop:
                return
            variant = tier["variant_index"][rows]
            if to_shared is not None:
                variant = to_shared[variant]
            analysis = np.repeat(np.arange(first, last), np.diff(offsets[first:last + 1]))
            key = analysis * (OFF + 1) + bins[variant]
            # Rows are in genomic order, so a slice's rows are one run.
            runs = np.flatnonzero(np.r_[True, key[1:] != key[:-1]])
            z = np.abs(tier["z"][rows])
            # Zarr reads a lost chunk as zeros, which would pass for a slice with no hits or a hit in the first.
            if not z.min() >= cut or np.any((np.diff(variant.astype(np.int64)) <= 0) & (np.diff(analysis) == 0)):
                raise CatalogError(f"{component}: its Top-Hit tier holds rows that are no Top Hits, or out of order")
            np.maximum.at(found.reshape(-1), key[runs], np.maximum.reduceat(z, runs))

        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(band, cuts[:-1].tolist(), cuts[1:].tolist()))
    if unread.any():
        raise CatalogError(f"{store}: its Top-Hit tiers do not hold the n_hits_5e4 of its analyses.tsv")
    return found[:, :OFF]


def clump_leads(store: Path, layout: str, loci: np.ndarray, found: np.ndarray) -> np.ndarray:
    """How many Clump Leads each Analysis has in each slice. `loci` is how many each has, -1 where not clumped.

    `found` is what `strongest` gave: a lead is a Top Hit, so its slice is at least that high.
    """
    n_analyses, bins = len(loci), variant_bins(store)
    leads = np.zeros((n_analyses, OFF + 1), dtype=np.int64)
    # A lead is the row that names itself, by its place among its Analysis's rows: those of a Hybrid's Dense
    # Component, then those of its overflow (store-format §18.1).
    before = np.zeros(n_analyses, dtype=np.int64)
    for component, to_shared in reversed(list(_components(store, layout))):
        tier = index_group(zarr.open_group(component / "data.zarr", mode="r"))[
            threshold_key(silhouettes.LEAD_THRESHOLD)]
        offsets = tier["analysis_offsets"][:].astype(np.int64)
        lead = tier["clumps/default/lead"][:]
        if len(offsets) != n_analyses + 1 or offsets[-1] != len(lead):
            raise CatalogError(f"{component}: its clumps are not of its Top-Hit tier")
        analysis = np.repeat(np.arange(n_analyses), np.diff(offsets))
        rows = np.flatnonzero(lead == np.arange(len(lead)) - offsets[analysis] + before[analysis])
        before += np.diff(offsets)
        variant = tier["variant_index"][:][rows]
        if to_shared is not None:
            variant = to_shared[variant]
        np.add.at(leads, (analysis[rows], bins[variant]), 1)
    clumped = loci >= 0
    leads[~clumped] = 0
    if np.any(leads.sum(axis=1)[clumped] != loci[clumped]):
        raise CatalogError(f"{store}: its Clump Leads are not the n_loci_5e8 of its analyses.tsv")
    drawn = leads[:, :OFF]
    if np.any(found[drawn > 0] < z_critical(silhouettes.LEAD_THRESHOLD) - 1e-4):
        raise CatalogError(f"{store}: a Clump Lead lies where no Top Hit does")
    return drawn


def observed_counts(store: Path, layout: str, imputed: np.ndarray, workers: int) -> np.ndarray:
    """How many associations each Analysis's source reported: those the Store holds, less the `imputed`."""
    held = np.zeros(len(imputed), dtype=np.int64)
    for component, _ in _components(store, layout):
        group = zarr.open_group(component / "data.zarr", mode="r")
        ragged = "ragged" in group
        z = group["ragged/z"] if ragged else group["z"]
        if z.dtype != np.int16:
            raise CatalogError(f"{component}: its Z is {z.dtype}, whose missing code is not known here")
        if z.fill_value != MISSING_Z and z.nchunks_initialized < z.nchunks:
            raise CatalogError(f"{component}: part of its Z is lost, and would read as associations")
        # A whole shard at a time: a part of one costs nearly as much to read.
        if ragged:
            offsets = group["ragged/offsets"][:].astype(np.int64)
            if (len(offsets) != len(held) + 1 or offsets[0] != 0 or offsets[-1] != z.shape[0]
                    or np.any(np.diff(offsets) < 0)):
                raise CatalogError(f"{component}: its offsets do not fit its associations")

            band = max(1, BAND_ROWS // z.chunks[0]) * z.chunks[0]  # never half a chunk

            def count(first: int) -> np.ndarray:
                last = min(first + band, z.shape[0])
                before = np.concatenate([[0], np.cumsum(z[first:last] != MISSING_Z)])
                return np.diff(before[np.clip(offsets, first, last) - first])

            parts = [(first,) for first in range(0, z.shape[0], band)]
        else:
            if z.shape[1] != len(held):
                raise CatalogError(f"{component}: its Z holds {z.shape[1]} Analyses, not {len(held)}")
            rows, columns = z.shards or z.chunks

            def count(row: int, column: int) -> np.ndarray:
                found = np.zeros(len(held), dtype=np.int64)
                found[column:column + columns] = np.count_nonzero(
                    z[row:row + rows, column:column + columns] != MISSING_Z, axis=0)
                return found

            parts = [(row, column) for row in range(0, z.shape[0], rows) for column in range(0, z.shape[1], columns)]
        with ThreadPoolExecutor(workers) as pool:
            for found in pool.map(lambda part: count(*part), parts):
                held += found
    if np.any(held < imputed):
        raise CatalogError(f"{store}: an Analysis holds fewer associations than its completion_n_imputed_total")
    return held - imputed


def scored_plane(store: Path, layout: str) -> tuple[Path, zarr.Group, bool]:
    """The component whose associations may be imputed (a Hybrid's overflow never is), its plane, and whether it is Ragged."""
    component = dense_component_path(store) if layout == "hybrid" else store
    group = zarr.open_group(component / "data.zarr", mode="r")
    return component, group["ragged"] if "ragged" in group else group, "ragged" in group


def block_counts(data: Path, bands: np.ndarray, row: int, column: int) -> np.ndarray:
    """One shard of a Dense plane: how many scores each of its Analyses has, by band and code."""
    score = zarr.open_group(data, mode="r")["r2_pred"]
    rows, columns = score.shards or score.chunks
    return code_counts(score[row:row + rows, column:column + columns], bands)


def code_counts(score: np.ndarray, bands: np.ndarray) -> np.ndarray:
    """How many scores each column has, by band and code."""
    codes, n_bands = imputation.R2_NONE + 1, imputation.N_BANDS + 1
    part = np.ascontiguousarray(score.T)
    key = bands * codes

    def of(code: np.ndarray) -> np.ndarray:
        scored = np.flatnonzero(code != imputation.R2_NONE)  # most are not
        return np.bincount(key[scored] + code[scored], minlength=n_bands * codes)

    return np.stack([of(code) for code in part]).reshape(-1, n_bands, codes)


def score_bands(component: Path, plane: zarr.Group, n_variants: int) -> np.ndarray:
    """The band of each variant of a plane that holds scores, once its `r2_pred` and `eaf_reference` are as they must be."""
    if "r2_pred" not in plane or "eaf_reference" not in plane:
        raise CatalogError(f"{component}: it holds imputed associations, and no r2_pred or eaf_reference")
    score, frequency = plane["r2_pred"], plane["eaf_reference"]
    if score.dtype != np.uint8 or score.fill_value != imputation.R2_NONE:
        raise CatalogError(f"{component}: its r2_pred is {score.dtype} filled with {score.fill_value}")
    if frequency.shape[0] != n_variants:
        raise CatalogError(f"{component}: it has {frequency.shape[0]} panel frequencies, not {n_variants}")
    return imputation.band_of(frequency[:])


def ragged_offsets(component: Path, plane: zarr.Group, n_analyses: int) -> np.ndarray:
    """Where each Analysis's rows begin, once they fit a Ragged plane's arrays and none of `variant_index` is lost."""
    offsets, variant_index, n = plane["offsets"][:].astype(np.int64), plane["variant_index"], plane["z"].shape[0]
    if (len(offsets) != n_analyses + 1 or offsets[0] != 0 or np.any(np.diff(offsets) < 0) or not offsets[-1] == n == variant_index.shape[0]
            or ("r2_pred" in plane and plane["r2_pred"].shape[0] != n)):
        raise CatalogError(f"{component}: its offsets do not fit its associations")
    # A lost part would read as the first variant.
    if variant_index.nchunks_initialized < variant_index.nchunks:
        raise CatalogError(f"{component}: part of its variant_index is lost")
    return offsets


def ragged_rows(component: Path, variant_index: zarr.Array, offsets: np.ndarray, n_variants: int, first: int, last: int) -> tuple[np.ndarray, np.ndarray]:
    """The Analysis and the variant of each of these rows, once they are in order and on the axis."""
    before = min(first, 1)  # the row before, so that the order is checked from one band to the next
    variant = variant_index[first - before:last].astype(np.int64)
    row = np.searchsorted(offsets, np.arange(first - before, last), side="right") - 1
    if variant.min() < 0 or variant.max() >= n_variants or np.any((np.diff(variant) <= 0) & (np.diff(row) == 0)):
        raise CatalogError(f"{component}: its variants are out of order, or not on its axis")
    return row[before:], variant[before:]


def ragged_code_counts(code: np.ndarray, row: np.ndarray, band: np.ndarray, n_analyses: int) -> np.ndarray:
    """How many scores each Analysis has among these rows, by band and code."""
    shape = n_analyses, imputation.N_BANDS + 1, imputation.R2_NONE + 1
    scored = np.flatnonzero(code != imputation.R2_NONE)
    return np.bincount((row[scored] * shape[1] + band[scored]) * shape[2] + code[scored], minlength=int(np.prod(shape))).reshape(shape)


def score_counts(store: Path, layout: str, imputed: np.ndarray, workers: int, counted: np.ndarray | None = None) -> np.ndarray:
    """How many of each Analysis's imputed associations have each `r2_pred` code, by band of panel frequency.

    `counted` is those counts, unchecked, where `block_coverage` has made them.
    """
    if counted is not None:
        return _checked_scores(store, counted, imputed)
    component, plane, ragged = scored_plane(store, layout)
    bands = score_bands(component, plane, len(np.load(component / "variant_position.npy", mmap_mode="r")) if ragged else plane["z"].shape[0])
    score = plane["r2_pred"]
    codes, n_bands = imputation.R2_NONE + 1, imputation.N_BANDS + 1  # the last of each is none
    found = np.zeros((len(imputed), n_bands, codes), dtype=np.int64)
    if ragged:
        offsets = ragged_offsets(component, plane, len(imputed))
        band_rows = max(1, BAND_ROWS // score.chunks[0]) * score.chunks[0]
        parts = [(first,) for first in range(0, score.shape[0], band_rows)]

        def count(first: int) -> tuple[int, np.ndarray]:
            code = score[first:first + band_rows]
            row, variant = ragged_rows(component, plane["variant_index"], offsets, len(bands), first, first + len(code))
            return 0, ragged_code_counts(code, row, bands[variant], len(imputed))
    else:
        if score.shape != (len(bands), len(imputed)):
            raise CatalogError(f"{component}: its r2_pred is {score.shape}, not {(len(bands), len(imputed))}")
        rows, columns = score.shards or score.chunks
        parts = [(row, column) for row in range(0, score.shape[0], rows) for column in range(0, score.shape[1], columns)]

        def count(row: int, column: int) -> tuple[int, np.ndarray]:
            run = pool.submit(block_counts, component / "data.zarr", bands[row:row + rows], row, column) if pool else None
            return column, run.result() if run else block_counts(component / "data.zarr", bands[row:row + rows], row, column)

    # Zarr decodes a Dense plane's many small chunks one at a time, whatever the threads, so a large one is read by processes.
    large = not ragged and score.size >= LARGE_PLANE and workers > 1
    with (ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn")) if large
          else contextlib.nullcontext()) as pool, ThreadPoolExecutor(workers) as threads:
        for first, part in threads.map(lambda part: count(*part), parts):
            found[first:first + len(part)] += part
    return _checked_scores(store, found, imputed)


def _checked_scores(store: Path, found: np.ndarray, imputed: np.ndarray) -> np.ndarray:
    found = found[:, :, :-1]
    if np.any(found.sum(axis=(1, 2)) != imputed):
        raise CatalogError(f"{store}: its r2_pred scores are not the completion_n_imputed_total of its analyses.tsv")
    if found[:, :, 0].any():
        raise CatalogError(f"{store}: an imputed association has a score of 0, which no Store may hold")
    if found[:, -1].any():
        raise CatalogError(f"{store}: an imputed association has no panel frequency")
    return found[:, :-1]


def block_index(store: Path) -> np.ndarray:
    """Each variant's place in `coverage.blocks()`; then, one past them, elsewhere on chromosomes 1 to 22, and off them."""
    at = coverage.blocks()
    positions = np.load(store / "variant_position.npy", mmap_mode="r")
    names = [name.decode() for name in np.load(store / "variant_position_chromosomes.npy").tolist()]
    offsets = np.load(store / "variant_position_chromosome_offsets.npy").astype(np.int64)
    found = np.full(len(positions), len(at.share) + 1, dtype=np.int32)
    for name, first, last in zip(names, offsets[:-1], offsets[1:]):
        if not name.isdigit() or last == first:
            continue
        here = np.array([i for i, chromosome in enumerate(at.chromosome) if chromosome == name])
        block = (np.asarray(positions[first:last], dtype=np.int64) - 1) // coverage.BLOCK_BP
        place = np.full(max(int(block.max()), int(at.start[here].max())) + 1, len(at.share), dtype=np.int32)
        place[at.start[here]] = here
        found[first:last] = place[block]
    return found


def observed_in_blocks(data: Path, block: np.ndarray, bands: np.ndarray | None, row: int, column: int,
                       ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray | None]:
    """One shard of a Dense plane: the observed associations of each of its Analyses in each run of one block, how
    many were imputed, and given `bands` their `code_counts`. An association is observed where it has a Z and no
    `r2_pred` Score."""
    group = zarr.open_group(data, mode="r")
    z = group["z"]
    rows, columns = z.shards or z.chunks
    held = z[row:row + rows, column:column + columns] != MISSING_Z
    imputed, codes = np.zeros(held.shape[1], dtype=np.int64), None
    if "r2_pred" in group:
        score = group["r2_pred"][row:row + rows, column:column + columns]
        codes = None if bands is None else code_counts(score, bands)
        scored = score != imputation.R2_NONE
        scored &= held
        imputed += np.count_nonzero(scored, axis=0)
        held ^= scored
    starts = np.flatnonzero(np.r_[True, block[1:] != block[:-1]])  # rows are in genomic order, so a block's are one run
    counts = np.stack([np.count_nonzero(held[a:b], axis=0) for a, b in zip(starts, [*starts[1:], len(block)])])
    return block[starts], counts, imputed, codes


def block_coverage(store: Path, layout: str, imputed: np.ndarray, workers: int, scores: dict | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Each Analysis's observed associations in each block, on chromosomes 1 to 22, and in all, from both components.

    Given `scores`, the `score_counts` of a Store that holds imputed associations are put there as `counts`, unchecked.
    """
    block, scored = block_index(store), np.zeros(len(imputed), dtype=np.int64)
    found = np.zeros((len(imputed), len(coverage.blocks().share) + 2), dtype=np.int64)
    for component, to_shared in _components(store, layout):
        data = component / "data.zarr"
        group = zarr.open_group(data, mode="r")
        here = block if to_shared is None else block[to_shared]
        ragged = "ragged" in group
        z = group["ragged/z"] if ragged else group["z"]
        if z.dtype != np.int16 or (z.fill_value != MISSING_Z and z.nchunks_initialized < z.nchunks):
            raise CatalogError(f"{component}: its Z is {z.dtype}, or part of it is lost, and would read as associations")
        bands = None
        if scores is not None and imputed.any() and component == scored_plane(store, layout)[0]:
            bands = score_bands(component, group["ragged"] if ragged else group, len(here))
            scores["counts"] = np.zeros((len(imputed), imputation.N_BANDS + 1, imputation.R2_NONE + 1), dtype=np.int64)
        if ragged:
            offsets = ragged_offsets(component, group["ragged"], len(imputed))
            band = max(1, BAND_ROWS // z.chunks[0]) * z.chunks[0]

            score = group["ragged/r2_pred"] if "ragged/r2_pred" in group else None

            def count(first: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray | None]:
                held = z[first:first + band] != MISSING_Z
                row, variant = ragged_rows(component, group["ragged/variant_index"], offsets, len(here), first, first + len(held))
                part, codes = np.zeros(len(imputed), dtype=np.int64), None
                if score is not None:
                    code = score[first:first + band]
                    codes = None if bands is None else ragged_code_counts(code, row, bands[variant], len(imputed))
                    given = held & (code != imputation.R2_NONE)
                    part += np.bincount(row[given], minlength=len(part))
                    held &= ~given
                return *np.unique(row[held] * found.shape[1] + here[variant[held]], return_counts=True), part, codes

            with ThreadPoolExecutor(workers) as threads:
                for keys, n, part, codes in threads.map(count, range(0, z.shape[0], band)):
                    found.reshape(-1)[keys] += n
                    scored += part
                    if codes is not None:
                        scores["counts"] += codes
            continue
        if z.shape != (len(here), len(imputed)) or ("r2_pred" in group and (group["r2_pred"].shape, group["r2_pred"].shards or group["r2_pred"].chunks) != (z.shape, z.shards or z.chunks)):
            raise CatalogError(f"{component}: its Z or r2_pred does not fit its variants and Analyses")
        rows, columns = z.shards or z.chunks
        parts = [(row, column) for row in range(0, z.shape[0], rows) for column in range(0, z.shape[1], columns)]
        with (ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"))
              if z.size >= LARGE_PLANE and workers > 1 else ThreadPoolExecutor(workers)) as pool:
            runs = pool.map(observed_in_blocks, [data] * len(parts), [here[row:row + rows] for row, _ in parts],
                            [None if bands is None else bands[row:row + rows] for row, _ in parts], [row for row, _ in parts], [column for _, column in parts])
            for (_, column), (places, counts, n, codes) in zip(parts, runs):
                if codes is not None:
                    scores["counts"][column:column + len(n)] += codes
                scored[column:column + len(n)] += n
                np.add.at(found, (slice(column, column + len(n)), places), counts.T)
    if np.any(scored != imputed):
        raise CatalogError(f"{store}: its r2_pred scores are not the completion_n_imputed_total of its analyses.tsv")
    return found[:, :-2], found[:, :-1].sum(axis=1), found.sum(axis=1)


def _metadata(store: Path) -> tuple[bytes, bytes]:
    return (store / "manifest.json").read_bytes(), (store / "analyses.tsv").read_bytes()


def analysis_rows(analyses: bytes) -> list[dict[str, str]]:
    """The Store's Analyses by `analysis_index`, which its arrays are addressed by, whatever the file's order."""
    rows = csv.DictReader(io.StringIO(analyses.decode("utf-8"), newline=""), delimiter="\t")
    by_index = {int(row["analysis_index"] or ""): row for row in rows}
    if sorted(by_index) != list(range(len(by_index))):
        raise CatalogError("its analyses.tsv does not number its Analyses 0, 1, 2 and so on")
    return [by_index[i] for i in range(len(by_index))]


def read_store(store: Path, metadata: tuple[bytes, bytes], workers: int,
               coverage_of: Callable[[tuple[bytes, bytes]], coverage.Coverage | None] | None = None) -> silhouettes.Silhouettes | None:
    """A Store's silhouettes and counts, or None where its format is too old. A cis Store's slices are blank.

    `coverage_of` gives the coverage read with this metadata, whose counts are then not read again.
    """
    manifest = json.loads(metadata[0])
    if _older(manifest["format_version"]):
        return None
    if manifest.get("reference_assembly") != silhouettes.ASSEMBLY:
        raise CatalogError(f"{store}: its assembly is {manifest.get('reference_assembly')}, not {silhouettes.ASSEMBLY}")
    rows = analysis_rows(metadata[1])
    layout, cis = manifest["primary_layout"], manifest.get("association_coverage") == "cis"
    hits = np.array([0 if cis else int(row["n_hits_5e4"] or "") for row in rows], dtype=np.int64)
    z = np.zeros((len(rows), OFF), dtype=np.float32) if cis else strongest(store, layout, hits, workers)
    loci = np.array([int(row.get("n_loci_5e8") or -1) for row in rows], dtype=np.int64)
    # A release whose clumping was interrupted holds arrays that it does not declare (store-format §2).
    leads = (clump_leads(store, layout, loci, z) if manifest.get("clumps") and not cis
             else np.zeros(z.shape, dtype=np.int64))
    imputed = np.array([int(row.get("completion_n_imputed_total") or 0) for row in rows], dtype=np.int64)
    counted = coverage_of(metadata) if coverage_of else None
    observed = counted.observed if counted else observed_counts(store, layout, imputed, workers)
    log10_p = np.zeros(z.shape)
    log10_p[z > 0] = np.abs(log10_p_two_sided(z[z > 0]))
    if _metadata(store) != metadata:
        raise CatalogError(f"{store} was replaced while it was read; run this again")
    return silhouettes.Silhouettes([row["analysis_id"] for row in rows], silhouettes.encode(log10_p),
                                   np.minimum(leads, 255).astype(np.uint8), observed, drawn=not cis)


def read_imputation(store: Path, metadata: tuple[bytes, bytes], workers: int, scores: dict | None = None) -> imputation.Imputation | None:
    """A Store's imputation summaries, or None where nothing in it was imputed or its format is too old."""
    manifest = json.loads(metadata[0])
    if _older(manifest["format_version"]):
        return None
    rows = analysis_rows(metadata[1])
    imputed = np.array([int(row.get("completion_n_imputed_total") or 0) for row in rows], dtype=np.int64)
    if not imputed.any():
        return None
    counted = scores.get("counts") if scores and scores.get("metadata") == metadata else None
    counts = score_counts(store, manifest["primary_layout"], imputed, workers, counted)
    if _metadata(store) != metadata:
        raise CatalogError(f"{store} was replaced while it was read; run this again")
    return imputation.summarise([row["analysis_id"] for row in rows], counts)


def read_coverage(store: Path, metadata: tuple[bytes, bytes], workers: int, scores: dict | None = None) -> coverage.Coverage | None:
    """A Store's observed associations by block, or None where it does not cover the genome or its format is too old.

    Given `scores`, what `read_imputation` needs of the same pass is put there, with the metadata it was read with.
    """
    manifest = json.loads(metadata[0])
    if _older(manifest["format_version"]) or manifest.get("association_coverage") != "gwas":
        return None
    if manifest.get("reference_assembly") != silhouettes.ASSEMBLY:
        raise CatalogError(f"{store}: its assembly is {manifest.get('reference_assembly')}, not {silhouettes.ASSEMBLY}")
    rows = analysis_rows(metadata[1])
    imputed = np.array([int(row.get("completion_n_imputed_total") or 0) for row in rows], dtype=np.int64)
    counts, autosomal, observed = block_coverage(store, manifest["primary_layout"], imputed, workers, scores)
    if _metadata(store) != metadata:
        raise CatalogError(f"{store} was replaced while it was read; run this again")
    if scores is not None:
        scores["metadata"] = metadata
    return coverage.Coverage([row["analysis_id"] for row in rows], counts.astype(np.int32), autosomal, observed)


def _held(kind: ModuleType, output: Path, store_id: str, metadata: tuple[bytes, bytes]):
    """What the file there holds, or None unless it is up to date. A damaged one is not, and is written again."""
    try:
        return kind.current(kind.read(output, store_id), *metadata)
    except ValueError:
        return None


def _make(kind: ModuleType, reader: Callable, store: Path, output: Path, store_id: str, workers: int, force: bool) -> str:
    """Write one Store's file of one kind unless it is up to date, and say what was done."""
    metadata = _metadata(store)
    if not force and _held(kind, output, store_id, metadata) is not None:
        return "up to date"
    found = reader(store, metadata, workers)
    if found is None:
        return f"not made: {NOT_MADE[kind]}, or a format before {OLDEST}"
    target = kind.path_of(output, store_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(f".{os.getpid()}.partial")
    partial.write_bytes(kind.to_bytes(found, *metadata))
    os.replace(partial, target)
    return f"read for {len(found.analysis_ids)} Analyses"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="make_silhouettes", description=__doc__.split("\n")[0])
    parser.add_argument("--registry", type=Path, default=paths.REPO_ROOT / "stores")
    parser.add_argument("--artifact-root", type=Path, default=None)
    parser.add_argument("--output-root", type=Path, default=None, help="write under this root instead")
    parser.add_argument("--store", action="append", help="only this Store (repeatable)")
    parser.add_argument("--force", action="store_true", help="read again what is up to date: after a repair that changed a hit's z, or a Clump Lead, and no count")
    parser.add_argument("--stage", action="store_true", help="read and write a staged Artifact Root only")
    parser.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 1))
    args = parser.parse_args(argv)
    try:
        if args.stage:
            if args.artifact_root is None or args.output_root is not None:
                raise paths.StageIsolationError("--stage requires --artifact-root and takes no --output-root")
            root, _ = paths.staged_roots(args.artifact_root, args.registry)
            publish.require_staged_catalog(root)
            paths.require_no_serving_aliases([root / "catalog" / silhouettes.DIRNAME])
        elif paths.serving_paths_configured():
            raise paths.StageIsolationError("serving paths are set; pass --stage with explicit staged paths")
        else:
            root = paths.artifact_root(args.artifact_root)
    except paths.StageIsolationError as exc:
        print(f"silhouettes: refused: {exc}", file=sys.stderr)
        return 1
    output = args.output_root or root
    failed = 0
    for store_id in args.store or registered_store_ids(args.registry):
        if not paths.is_valid_store_id(store_id):
            print(f"{store_id!r} is not a Store id", file=sys.stderr)
            failed += 1
            continue
        store = paths.store_path(store_id, root=root)
        if not (store / "manifest.json").is_file():
            print(f"{store_id}: not built here")
            continue
        # Coverage first: the others take its counts.
        scores: dict | None = {}
        try:
            if not args.force and _held(imputation, output, store_id, _metadata(store)) is not None:
                scores = None  # not needed
        except OSError:
            pass  # said below
        for name, kind, reader in (
                ("coverage", coverage, functools.partial(read_coverage, scores=scores)),
                ("silhouettes", silhouettes, functools.partial(
                    read_store, coverage_of=functools.partial(_held, coverage, output, store_id))),
                ("imputation", imputation, functools.partial(read_imputation, scores=scores))):
            began = time.monotonic()
            try:
                said = _make(kind, reader, store, output, store_id, args.workers, args.force)
            except (CatalogError, OSError, ValueError, KeyError) as exc:
                print(f"{store_id}: {name} failed: {exc}", file=sys.stderr)
                failed += 1
                continue
            print(f"{store_id}: {name} {said}, {time.monotonic() - began:.1f} s", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
