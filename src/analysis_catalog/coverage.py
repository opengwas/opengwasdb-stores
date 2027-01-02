"""Where a genome-wide Analysis has almost no observed associations (#424), so that opengwas.io can warn of it.

Imputation fills such a region with low `r2_pred` Scores, and no score that compares imputed with observed values
can be made there: finding no association in it is not evidence that there is none.

`pixi run silhouettes` (`analysis_catalog.make_silhouettes`) counts each Analysis's observed associations in the
blocks of `BLOCKS_TSV` into ``catalog/silhouettes/<store_id>.coverage.npz``, and the Catalog build applies the rule
below to the counts, so the build still opens no Store and a changed rule reads none again.

The blocks are the 1 Mb blocks of chromosomes 1 to 22 that genome-wide Stores normally cover, clear of centromeres,
variable heterochromatin and acrocentric stalks. What is expected in a block is its usual share of an Analysis's
associations: the median of the Store's own well-covered Analyses or, in a block that they do not normally cover,
the share in the file. So a block that a whole Store lacks is still seen. The rule (owner, 2 January 2027): a **gap**
is `MIN_BLOCKS` or more blocks in a row that each hold under `LOW` of what is expected, where `MIN_EXPECTED` or more
are. Coverage is **uneven** where the median block that holds any has under `EVEN` of what is expected, as with an
array made for chosen regions.

Only a Store that means to cover the genome (`association_coverage` of `gwas`) is measured.
"""

from __future__ import annotations

import csv
import functools
import hashlib
import io
import json
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from analysis_catalog import silhouettes
from ogstores import paths

BLOCK_BP = 1_000_000
BLOCKS_TSV = paths.REPO_ROOT / "resources" / "annotations" / "coverage" / "blocks.tsv"
LOW, MIN_EXPECTED, MIN_BLOCKS, EVEN = 0.05, 20, 3, 0.6
#: A well-covered Analysis has this many observed associations; a block that the Store normally covers holds some
#: for `USUAL_SHARE` of them, and `USUAL_COUNT` for the median one.
WELL_COVERED, USUAL_SHARE, USUAL_COUNT = 2_000_000, 0.9, 200
#: With fewer well-covered Analyses than this, a Store's own medians are not used.
MIN_ANALYSES = 20


@dataclass(frozen=True)
class Blocks:
    chromosome: list[str]
    start: np.ndarray
    share: np.ndarray


@functools.lru_cache
def _read(path: Path) -> bytes:
    return path.read_bytes()


def content() -> bytes:
    """`BLOCKS_TSV`, read once in a build, so that the Catalog's version is of the blocks that its rows were made with."""
    return _read(BLOCKS_TSV)


def read_again() -> None:
    """Forget the blocks read before, as each build does when it begins."""
    _read.cache_clear()


def blocks() -> Blocks:
    rows = list(csv.DictReader(io.StringIO(content().decode("utf-8")), delimiter="\t"))
    return Blocks([row["chromosome"] for row in rows], np.array([int(row["start_mb"]) for row in rows]),
                  np.array([float(row["share"]) for row in rows]))


def layout() -> str:
    """What the counts are of. The shares are not in it: they are applied to the counts, so a change reads no Store again."""
    at = blocks()
    where = " ".join(f"{c}:{s}" for c, s in zip(at.chromosome, at.start.tolist()))
    return json.dumps({"block_bp": BLOCK_BP, "blocks": hashlib.sha256(where.encode("utf-8")).hexdigest()})


@dataclass(frozen=True)
class Coverage:
    """One Store's counts, by the order of its `analysis_ids`."""

    analysis_ids: list[str]
    #: Observed associations in each block, and in all of chromosomes 1 to 22.
    counts: np.ndarray
    autosomal: np.ndarray
    #: Every observed association, which is `analyses.n_observed`.
    observed: np.ndarray

    def expected(self) -> np.ndarray:
        """How many associations each Analysis would have in each block, were its coverage usual."""
        share = blocks().share
        good = self.autosomal >= WELL_COVERED
        if good.sum() >= MIN_ANALYSES:
            held = self.counts[good]
            usual = ((held > 0).mean(axis=0) >= USUAL_SHARE) & (np.median(held, axis=0) >= USUAL_COUNT)
            share = np.where(usual, np.median(held / self.autosomal[good, None], axis=0), share)
        return self.autosomal[:, None] * share

    def rows(self) -> Iterator[tuple[str, int, int, int, list[tuple[str, int, int]]]]:
        """Each Analysis, its blocks where enough are expected to tell, those in gaps, whether it is uneven, and its gaps as (chromosome, first Mb, end Mb)."""
        expected, at = self.expected(), blocks()
        checked = expected >= MIN_EXPECTED
        low = checked & (self.counts < LOW * expected)
        for analysis, here in enumerate(low):
            runs: list[list] = []
            for block in np.flatnonzero(here):
                chromosome, start = at.chromosome[block], int(at.start[block])
                if runs and runs[-1][0] == chromosome and runs[-1][2] == start:
                    runs[-1][2] = start + 1
                else:
                    runs.append([chromosome, start, start + 1])
            gaps = [(c, a, b) for c, a, b in runs if b - a >= MIN_BLOCKS]
            held = self.counts[analysis] > 0
            uneven = held.any() and np.median(self.counts[analysis][held] / expected[analysis][held]) < EVEN
            yield self.analysis_ids[analysis], int(checked[analysis].sum()), sum(b - a for _, a, b in gaps), int(uneven), gaps


def path_of(artifact_root: Path | str, store_id: str) -> Path:
    return silhouettes.path_of(artifact_root, store_id).with_name(f"{store_id}.coverage.npz")


def to_bytes(found: Coverage, manifest: bytes, analyses: bytes) -> bytes:
    buffer = io.BytesIO()
    np.savez_compressed(buffer, layout=np.array(layout()), store=np.array(silhouettes.store_digest(manifest, analyses)),
                        analysis_ids=np.array(found.analysis_ids, dtype=str), counts=found.counts,
                        autosomal=found.autosomal, observed=found.observed)
    return buffer.getvalue()


def current(content: bytes | None, manifest: bytes | None, analyses: bytes | None) -> Coverage | None:
    """The file's counts when it was read from the Store with these two files, in these blocks; else None.

    An unreadable file raises `ValueError`: it is a fault, not a Store without counts.
    """
    if content is None or manifest is None or analyses is None:
        return None
    try:
        with np.load(io.BytesIO(content), allow_pickle=False) as held:
            if str(held["layout"]) != layout() or str(held["store"]) != silhouettes.store_digest(manifest, analyses):
                return None
            found = Coverage(np.atleast_1d(held["analysis_ids"]).tolist(), held["counts"], held["autosomal"], held["observed"])
    except (KeyError, TypeError, AttributeError, OSError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        raise ValueError(f"not a coverage file: {exc}") from exc
    n = len(found.analysis_ids)
    if (found.counts.shape, found.autosomal.shape, found.observed.shape) != ((n, len(blocks().share)), (n,), (n,)):
        raise ValueError("its counts are not one for each Analysis and block")
    return found


def read(artifact_root: Path | str, store_id: str) -> bytes | None:
    try:
        return path_of(artifact_root, store_id).read_bytes()
    except FileNotFoundError:
        return None
