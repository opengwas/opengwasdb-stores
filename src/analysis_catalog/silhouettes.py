"""Manhattan silhouettes: the strongest association in each slice of the genome, one byte each (#424).

opengwas.io draws one on an Analysis's page. `pixi run silhouettes` (`analysis_catalog.make_silhouettes`)
reads them from a built Store's loosest Top-Hit tier into ``catalog/silhouettes/<store_id>.npz``, and the
Catalog build copies them into its `silhouettes` table. So the build still opens no Store: this module, which
it uses, knows only the file.

A slice is `BIN_BP` of one chromosome, never of two. Its byte is the height to draw, in steps of 1/`STEPS`:
-log10 P up to `LINEAR_TO`, then ten units for every tenfold of it (`height`), so one very strong locus does
not flatten the rest. 0 means no association there reached P = `THRESHOLD`, or that the Store holds none
there: the two are not told apart. Observed and imputed associations both count.

`leads` counts the Clump Leads in each slice, at P = `LEAD_THRESHOLD`. They are observed variants only, so a
slice can reach that height and have none.

The file also holds `observed`, how many associations each Analysis's source reported. No Store records it, and
counting them reads a whole plane. A cis-only Store has that count and blank slices, so no row of `silhouettes`.

A file is used only while the Store's `manifest.json` and `analyses.tsv` are the ones it was read with
(`current`): rebuilding a Top-Hit Index in place rewrites the hit counts of the second and not the first.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

#: Beside `versions/` under `<artifact-root>/catalog`.
DIRNAME = "silhouettes"
THRESHOLD = 5e-4
LEAD_THRESHOLD = 5e-8
BIN_BP = 6_000_000
STEPS = 6
LINEAR_TO = 10.0
ASSEMBLY = "GRCh38"
#: GRCh38 (GCA_000001405.15) lengths of the chromosomes drawn.
CHROMOSOMES: dict[str, int] = {
    "1": 248956422, "2": 242193529, "3": 198295559, "4": 190214555, "5": 181538259, "6": 170805979,
    "7": 159345973, "8": 145138636, "9": 138394717, "10": 133797422, "11": 135086622, "12": 133275309,
    "13": 114364328, "14": 107043718, "15": 101991189, "16": 90338345, "17": 83257441, "18": 80373285,
    "19": 58617616, "20": 64444167, "21": 46709983, "22": 50818468, "X": 156040895,
}
BINS_OF: dict[str, int] = {name: -(-length // BIN_BP) for name, length in CHROMOSOMES.items()}
N_BINS = sum(BINS_OF.values())


def layout() -> str:
    """What a reader needs to draw a row, as JSON: the Catalog's `catalog_meta.silhouette_layout`."""
    return json.dumps({"bin_bp": BIN_BP, "chromosomes": list(BINS_OF.items()), "steps": STEPS,
                       "linear_to": LINEAR_TO, "threshold": THRESHOLD,
                       "lead_threshold": LEAD_THRESHOLD, "assembly": ASSEMBLY})


def height(log10_p: np.ndarray) -> np.ndarray:
    """The height drawn for a -log10 P."""
    return np.where(log10_p <= LINEAR_TO, log10_p,
                    LINEAR_TO + 10 * np.log10(np.maximum(log10_p, LINEAR_TO) / LINEAR_TO))


def encode(log10_p: np.ndarray) -> np.ndarray:
    """-log10 P per slice as bytes; 0 stays 0, and a height past the last step is the last step."""
    return np.minimum(255, np.rint(height(log10_p) * STEPS)).astype(np.uint8)


def store_digest(manifest: bytes, analyses: bytes) -> str:
    return f"{hashlib.sha256(manifest).hexdigest()} {hashlib.sha256(analyses).hexdigest()}"


@dataclass(frozen=True)
class Silhouettes:
    """One Store's rows, by the order of its `analysis_ids`."""

    analysis_ids: list[str]
    bins: np.ndarray
    leads: np.ndarray
    observed: np.ndarray
    #: False for a cis-only Store, which has counts and no silhouettes.
    drawn: bool = True

    def counts(self) -> Iterator[tuple[str, int]]:
        yield from zip(self.analysis_ids, self.observed.tolist())

    def rows(self) -> Iterator[tuple[str, bytes, bytes]]:
        if not self.drawn:
            return
        for analysis_id, bins, leads in zip(self.analysis_ids, self.bins, self.leads):
            yield analysis_id, zlib.compress(bins.tobytes(), 9), zlib.compress(leads.tobytes(), 9)


def path_of(artifact_root: Path | str, store_id: str) -> Path:
    return Path(artifact_root) / "catalog" / DIRNAME / f"{store_id}.npz"


def to_bytes(silhouettes: Silhouettes, manifest: bytes, analyses: bytes) -> bytes:
    buffer = io.BytesIO()
    np.savez_compressed(buffer, layout=np.array(layout()), store=np.array(store_digest(manifest, analyses)),
                        analysis_ids=np.array(silhouettes.analysis_ids, dtype=str), bins=silhouettes.bins,
                        leads=silhouettes.leads, observed=silhouettes.observed,
                        drawn=np.array(silhouettes.drawn))
    return buffer.getvalue()


def current(content: bytes | None, manifest: bytes | None, analyses: bytes | None) -> Silhouettes | None:
    """The file's rows when it was read from the Store with these two files, in this layout
    and with every part; else None.

    An unreadable file raises `ValueError`: it is a fault, not a Store without silhouettes.
    """
    if content is None or manifest is None or analyses is None:
        return None
    try:
        with np.load(io.BytesIO(content), allow_pickle=False) as held:
            if not {"layout", "store"} <= set(held.files):
                raise ValueError("not a silhouettes file: it does not name its layout and Store")
            if str(held["layout"]) != layout() or str(held["store"]) != store_digest(manifest, analyses):
                return None
            found = Silhouettes(held["analysis_ids"].tolist(), held["bins"], held["leads"], held["observed"],
                                bool(held["drawn"]))
    except KeyError:  # written before the file held all of these
        return None
    except (OSError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        raise ValueError(f"not a silhouettes file: {exc}") from exc
    for name, held in (("bins", found.bins), ("leads", found.leads)):
        if held.dtype != np.uint8 or held.shape != (len(found.analysis_ids), N_BINS):
            raise ValueError(f"its {name} are {held.dtype} {held.shape}, not {N_BINS} bytes per Analysis")
    if found.observed.dtype != np.int64 or found.observed.shape != (len(found.analysis_ids),):
        raise ValueError("its observed counts are not one integer per Analysis")
    return found


def read(artifact_root: Path | str, store_id: str) -> bytes | None:
    try:
        return path_of(artifact_root, store_id).read_bytes()
    except FileNotFoundError:
        return None
