"""How well each Analysis's imputed associations are predicted, by the panel's minor allele frequency (#424).

opengwas.io draws it on an Analysis's page. `pixi run silhouettes` (`analysis_catalog.make_silhouettes`) reads
the `r2_pred` Scores (opengwasdb ADR 0116) of a built Store into ``catalog/silhouettes/<store_id>.imputation.npz``,
and the Catalog build copies them into its `imputation_quality` table. So the build still opens no Store.

For each Analysis and band of frequency: how many associations were imputed, their mean score, and the scores at
`PERCENTILES`. The frequency is the LD Reference Panel's (`eaf_reference`), whose minor allele is the one banded.
A score is a prediction from the panel, not a test against values that were measured.

A file is used only while the Store's `manifest.json` and `analyses.tsv` are the ones it was read with.
"""

from __future__ import annotations

import io
import json
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from analysis_catalog import silhouettes

#: Where each band of minor allele frequency starts, and where the last ends: near-equal steps of its logarithm.
EDGES: tuple[float, ...] = (0.0, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5)
N_BANDS = len(EDGES) - 1
PERCENTILES: tuple[int, ...] = (5, 25, 50, 75, 95)
#: A Store holds a score as a byte, `code / R2_STEPS`; `R2_NONE` is an association that was not imputed.
R2_STEPS = 254
R2_NONE = 255


def layout() -> str:
    return json.dumps({"edges": EDGES, "percentiles": PERCENTILES, "steps": R2_STEPS})


def band_of(frequency: np.ndarray) -> np.ndarray:
    """The band of each panel frequency; `N_BANDS` where it has none, or one of 0 or 1, which nothing is imputed at
    and which a lost part of the array would read as."""
    minor = np.minimum(frequency, 1 - frequency.astype(np.float64))
    known = minor > 0
    # Rounded, so that a float32 0.995 is at 0.005 and not below it.
    near = np.round(np.where(known, minor, 0), 7)
    return np.where(known, np.searchsorted(EDGES[1:-1], near, side="right"), N_BANDS).astype(np.uint16)


@dataclass(frozen=True)
class Imputation:
    """One Store's summaries, by the order of its `analysis_ids`; then by band."""

    analysis_ids: list[str]
    n: np.ndarray
    mean: np.ndarray
    #: The codes at `PERCENTILES`; 0 for an empty band.
    percentiles: np.ndarray

    def rows(self) -> Iterator[tuple[str, float, float, int, float, *tuple[float, ...]]]:
        for analysis, band in zip(*np.nonzero(self.n)):
            codes = self.percentiles[analysis, band].tolist()
            yield (self.analysis_ids[analysis], EDGES[band], EDGES[band + 1], int(self.n[analysis, band]),
                   round(float(self.mean[analysis, band]), 4), *(round(code / R2_STEPS, 4) for code in codes))


def summarise(analysis_ids: list[str], counts: np.ndarray) -> Imputation:
    """`counts` is how many associations each Analysis has in each band with each code."""
    n = counts.sum(axis=2)
    with np.errstate(invalid="ignore"):
        mean = np.nan_to_num(counts @ np.arange(counts.shape[2]) / n / R2_STEPS)
    up_to = counts.cumsum(axis=2)
    # The least code that at least this share of the band's associations do not pass.
    percentiles = np.stack([(up_to * 100 < percent * n[:, :, None]).sum(axis=2) for percent in PERCENTILES], axis=2)
    return Imputation(analysis_ids, n.astype(np.int64), mean, percentiles.astype(np.uint8))


def path_of(artifact_root: Path | str, store_id: str) -> Path:
    return silhouettes.path_of(artifact_root, store_id).with_name(f"{store_id}.imputation.npz")


def to_bytes(found: Imputation, manifest: bytes, analyses: bytes) -> bytes:
    buffer = io.BytesIO()
    np.savez_compressed(buffer, layout=np.array(layout()), store=np.array(silhouettes.store_digest(manifest, analyses)),
                        analysis_ids=np.array(found.analysis_ids, dtype=str), n=found.n, mean=found.mean,
                        percentiles=found.percentiles)
    return buffer.getvalue()


def current(content: bytes | None, manifest: bytes | None, analyses: bytes | None) -> Imputation | None:
    """The file's summaries when it was read from the Store with these two files, in this layout; else None.

    An unreadable file raises `ValueError`: it is a fault, not a Store without summaries.
    """
    if content is None or manifest is None or analyses is None:
        return None
    try:
        with np.load(io.BytesIO(content), allow_pickle=False) as held:
            if str(held["layout"]) != layout() or str(held["store"]) != silhouettes.store_digest(manifest, analyses):
                return None
            found = Imputation(np.atleast_1d(held["analysis_ids"]).tolist(), held["n"], held["mean"], held["percentiles"])
    except (KeyError, TypeError, AttributeError, OSError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        raise ValueError(f"not an imputation file: {exc}") from exc
    shape = (len(found.analysis_ids), N_BANDS)
    if (found.n.shape, found.mean.shape, found.percentiles.shape) != (shape, shape, (*shape, len(PERCENTILES))):
        raise ValueError("its summaries are not one for each Analysis and band")
    return found


def read(artifact_root: Path | str, store_id: str) -> bytes | None:
    try:
        return path_of(artifact_root, store_id).read_bytes()
    except FileNotFoundError:
        return None
