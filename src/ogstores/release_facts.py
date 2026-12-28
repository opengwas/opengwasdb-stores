"""What a Store Release holds, measured from its tree and its own tables without opening a plane (#643).

A same-ID correction (`publish_correction`) publishes a release no build phase
registered, so no step record says what it holds. These are measured on the
release instead, cheaply and engine-free:

- `n_variants`: the length of the release's own variant axis, read from the
  header of its position sidecar, `variant_position.npy` ("every variant's
  position, in row order"). Not `provenance.n_variants` from `opengwasdb info`,
  which a completed Dense release carries from before its completion: OGS-00009's
  corrected record said 9,846,080 for an axis of 20,931,948. A release without
  the sidecar (a 0.2 Hybrid) has no count here;
- `has_hm3`, `has_rho`, `has_clumps`: whether the HM3 Indexed Variant Subset,
  the Rho Matrix and the Clumps are there, by `stat` alone, under the release's
  `data.zarr` or a Hybrid's `dense/data.zarr`, as `post_steps_held` sees them;
- `n_loci_5e8`, `n_unclumped_5e8`: the totals the engine's `clump` prints, over
  the clumped Analyses of the release's own `analyses.tsv`, where `clump`
  writes them: null when it clumped none, never a false 0, and null when the
  release holds no Clumps.

A fact the tree cannot say is left out of `measure`'s answer, never guessed.
Reading the axis header and the Analysis table, which `publish_correction`
already reads (`physical_table`), is not inspecting a plane: no chunk, shard
or Zarr metadata is opened (ADR 0023, as `store_size` stats files).
"""

from __future__ import annotations

import ast
import csv
import io
import struct
from pathlib import Path
from typing import Any

from ogstores.audit_indexed_subsets import DEFAULT_SUBSET_NAME

#: The `observed` keys `measure` reports, in `register.OBSERVED_FIELDS` order.
RELEASE_FACT_FIELDS: tuple[str, ...] = (
    "n_variants", "has_hm3", "has_rho", "has_clumps", "n_loci_5e8", "n_unclumped_5e8")

#: The position sidecar: one entry per variant of the release's axis, in row order.
VARIANT_AXIS: str = "variant_position.npy"

#: Where a release keeps its post-step outputs: its own `data.zarr`, or a Hybrid's Dense Component's.
ZARR_ROOTS: tuple[str, ...] = ("data.zarr", "dense/data.zarr")

#: The Indexed Variant Subset `has_hm3` reports, as `register.store_facts` does.
HM3: str = DEFAULT_SUBSET_NAME

#: The columns `clump` writes into the release's `analyses.tsv` (opengwasdb ADR 0106).
CLUMP_COUNT_COLUMNS: tuple[str, ...] = ("n_loci_5e8", "n_unclumped_5e8")

_NPY_MAGIC = b"\x93NUMPY"


class ReleaseFactError(ValueError):
    """The release's tree holds something these facts cannot be read from: named, never guessed around."""


def zarr_roots(store: Path) -> list[Path]:
    return [store / root for root in ZARR_ROOTS]


def holds_rho(store: Path) -> bool:
    return any((root / "rho").is_dir() for root in zarr_roots(store))


def holds_subset(store: Path, name: str) -> bool:
    return any((root / "indexed_subsets" / name).is_dir() for root in zarr_roots(store))


def holds_clumps(store: Path) -> bool:
    return any(any(path.is_dir() for path in root.glob("top_hits/*/clumps")) for root in zarr_roots(store))


def holds_top_hits(store: Path) -> bool:
    return any((root / "top_hits").is_dir() for root in zarr_roots(store))


def variant_axis_length(store: Path) -> int | None:
    """The release's variant axis length from its position sidecar's `.npy` header, or None without one."""
    path = store / VARIANT_AXIS
    if not path.is_file():
        return None
    with open(path, "rb") as handle:
        head = handle.read(10)
        if len(head) < 8 or not head.startswith(_NPY_MAGIC):
            raise ReleaseFactError(f"{path} is not an .npy file")
        major = head[6]
        if major == 1:
            (length,) = struct.unpack("<H", head[8:10])
            start = 10
        elif major in (2, 3):
            handle.seek(8)
            (length,) = struct.unpack("<I", handle.read(4))
            start = 12
        else:
            raise ReleaseFactError(f"{path} is .npy version {major}, which this reader does not know")
        handle.seek(start)
        header = handle.read(length)
    try:
        described = ast.literal_eval(header.decode("utf-8" if major == 3 else "latin1"))
        shape = described["shape"]
    except (ValueError, SyntaxError, KeyError, TypeError, UnicodeDecodeError) as exc:
        raise ReleaseFactError(f"{path} has an unreadable .npy header: {exc}") from exc
    if not (isinstance(shape, tuple) and len(shape) == 1 and isinstance(shape[0], int) and shape[0] >= 0):
        raise ReleaseFactError(f"{path} has shape {shape!r}: a variant axis is one-dimensional")
    return shape[0]


def clump_totals(store: Path) -> dict[str, int | None] | None:
    """`n_loci_5e8` and `n_unclumped_5e8` over the clumped Analyses of the release's `analyses.tsv`.

    As the engine totals them (`clumps._total`): the sum of the cells that hold
    a count, and None when none does. None as a whole when the table has no
    such columns, since then it does not say. A cell that is not a
    non-negative integer is refused.
    """
    path = store / "analyses.tsv"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise ReleaseFactError(f"cannot read {path}: {exc}") from exc
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter="\t")
    if not set(CLUMP_COUNT_COLUMNS) <= set(reader.fieldnames or ()):
        return None
    counts: dict[str, list[int]] = {column: [] for column in CLUMP_COUNT_COLUMNS}
    for row in reader:
        for column in CLUMP_COUNT_COLUMNS:
            cell = (row.get(column) or "").strip()
            if not cell:
                continue
            if not cell.isdigit():
                raise ReleaseFactError(
                    f"{path}: {row.get('analysis_id')!r} has {column} {cell!r}, which is not a count")
            counts[column].append(int(cell))
    return {column: (sum(values) if values else None) for column, values in counts.items()}


def measure(store: Path) -> dict[str, Any]:
    """The `RELEASE_FACT_FIELDS` of the release at `store` that its tree can say, and only those."""
    facts: dict[str, Any] = {}
    axis = variant_axis_length(store)
    if axis is not None:
        facts["n_variants"] = axis
    facts["has_hm3"] = holds_subset(store, HM3)
    facts["has_rho"] = holds_rho(store)
    facts["has_clumps"] = holds_clumps(store)
    if facts["has_clumps"]:
        totals = clump_totals(store)
        if totals is not None:
            facts.update(totals)
    else:
        facts.update({column: None for column in CLUMP_COUNT_COLUMNS})
    return facts


__all__ = [
    "CLUMP_COUNT_COLUMNS", "HM3", "RELEASE_FACT_FIELDS", "ReleaseFactError", "VARIANT_AXIS", "ZARR_ROOTS",
    "clump_totals", "holds_clumps", "holds_rho", "holds_subset", "holds_top_hits", "measure",
    "variant_axis_length", "zarr_roots",
]
