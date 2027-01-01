"""`pixi run silhouettes`: read each built Store's Manhattan silhouettes for the Analysis Catalog (#424).

    pixi run silhouettes [--registry stores] [--artifact-root PATH] [--store OGS-00011 ...]

Writes `<artifact-root>/catalog/silhouettes/<store_id>.npz` (`analysis_catalog.silhouettes`) for every
registered Store that has none for the release on disk, and leaves the others alone. Run it before
`pixi run catalog`. It reads two arrays of the loosest Top-Hit tier, never the association planes, and
writes nothing else. A Store that covers only cis regions has no silhouette: it would be one bar.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import zarr
from ogquery.hybrid import dense_component_path, dense_to_shared_path
from ogquery.stats import log10_p_two_sided
from ogquery.top_hits import index_group, threshold_key

from analysis_catalog import silhouettes
from analysis_catalog.build import registered_store_ids
from analysis_catalog.errors import CatalogError
from ogstores import paths

BAND_ROWS = 1 << 23
#: Variants the silhouette does not draw (Y, MT) fall in this slice, which is dropped.
OFF = silhouettes.N_BINS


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


def strongest(store: Path, layout: str, n_analyses: int, workers: int) -> np.ndarray:
    """The largest |z| of each Analysis's Top Hits in each slice, 0 with none."""
    bins = variant_bins(store)
    found = np.zeros((n_analyses, OFF + 1), dtype=np.float32)
    for component, to_shared in _components(store, layout):
        tier = index_group(zarr.open_group(component / "data.zarr", mode="r"))[
            threshold_key(silhouettes.THRESHOLD)]
        offsets = tier["analysis_offsets"][:].astype(np.int64)
        if len(offsets) != n_analyses + 1:
            raise CatalogError(f"{component}: its Top-Hit tier holds {len(offsets) - 1} Analyses, not {n_analyses}")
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
            np.maximum.at(found.reshape(-1), key[runs], np.maximum.reduceat(np.abs(tier["z"][rows]), runs))

        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(band, cuts[:-1].tolist(), cuts[1:].tolist()))
    return found[:, :OFF]


def read_store(store: Path, workers: int) -> tuple[silhouettes.Silhouettes | None, bytes]:
    """A Store's silhouettes and the manifest they were read under; None where its coverage is cis."""
    content = (store / "manifest.json").read_bytes()
    manifest = json.loads(content)
    if manifest.get("association_coverage") == "cis":
        return None, content
    if manifest.get("reference_assembly") != silhouettes.ASSEMBLY:
        raise CatalogError(f"{store}: its assembly is {manifest.get('reference_assembly')}, not {silhouettes.ASSEMBLY}")
    lines = (store / "analyses.tsv").read_text(encoding="utf-8").splitlines()
    column = lines[0].split("\t").index("analysis_id")
    ids = [line.split("\t")[column] for line in lines[1:]]
    z = strongest(store, manifest["primary_layout"], len(ids), workers)
    log10_p = np.zeros(z.shape)
    log10_p[z > 0] = np.abs(log10_p_two_sided(z[z > 0]))
    if (store / "manifest.json").read_bytes() != content:
        raise CatalogError(f"{store} was replaced while it was read; run this again")
    return silhouettes.Silhouettes(ids, silhouettes.encode(log10_p)), content


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="make_silhouettes", description=__doc__.split("\n")[0])
    parser.add_argument("--registry", type=Path, default=paths.REPO_ROOT / "stores")
    parser.add_argument("--artifact-root", type=Path, default=None)
    parser.add_argument("--output-root", type=Path, default=None, help="write under this root instead")
    parser.add_argument("--store", action="append", help="only this Store (repeatable)")
    parser.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 1))
    args = parser.parse_args(argv)
    root = paths.artifact_root(args.artifact_root)
    failed = 0
    for store_id in args.store or registered_store_ids(args.registry):
        store = paths.store_path(store_id, root=root)
        target = silhouettes.path_of(args.output_root or root, store_id)
        began = time.monotonic()
        try:
            if not (store / "manifest.json").is_file():
                print(f"{store_id}: not built here")
                continue
            if not (store / "variant_position.npy").is_file():
                print(f"{store_id}: its format is older than the positions this needs, so no silhouette")
                continue
            held = target.read_bytes() if target.exists() else None
            if silhouettes.current(held, (store / "manifest.json").read_bytes()) is not None:
                print(f"{store_id}: up to date")
                continue
            found, manifest = read_store(store, args.workers)
            if found is None:
                print(f"{store_id}: cis only, so no silhouette")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_suffix(f".{os.getpid()}.partial")
            partial.write_bytes(silhouettes.to_bytes(found, manifest))
            os.replace(partial, target)
        except (CatalogError, OSError, ValueError, KeyError) as exc:
            print(f"{store_id}: failed: {exc}", file=sys.stderr)
            failed += 1
            continue
        print(f"{store_id}: {len(found.analysis_ids)} Analyses in {time.monotonic() - began:.1f} s", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
