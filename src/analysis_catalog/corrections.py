"""What was corrected in an Analysis, and which were left out of its Store, as the Analysis Catalog shows them (#424).

Read from a Release Bundle's own records, never inferred from its cells:

- ``sidecars/source_repairs.tsv``: the repair of the source file the Store was built from;
- the Validation Record's ``effect_scale_corrections``: the published corrections of the Store itself. A reviewed
  table under ``corrections/`` is not read, as one may not be published yet;
- ``sidecars/source_lifts.tsv`` and the manifest's ``source_genome_build``: positions converted from GRCh37;
- ``sidecars/exclusions.tsv``: the Analyses left out, and why.

An Analysis with none recorded has NULL, which does not say its source had no fault. Stdlib only, and it never
opens a Store.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from typing import Any

from ogstores import bundle as release_bundle

#: The build a source's positions were converted from: every listed Store is on GRCh38.
LIFTED_FROM: str = "GRCh37"


def rescaled(bundle: release_bundle.Bundle) -> Iterator[tuple[str, str]]:
    """Each (Analysis, basis) of the published effect-scale corrections, oldest first. ValueError on a malformed record."""
    record = bundle.validation
    entries = record.get(release_bundle.EFFECT_SCALE_HISTORY) if isinstance(record, Mapping) else None
    if entries is None:
        return
    if not isinstance(entries, list) or not all(isinstance(e, Mapping) for e in entries):
        raise ValueError(f"validation.yaml's {release_bundle.EFFECT_SCALE_HISTORY} is not a list of corrections")
    for entry in entries:
        for item in entry.get("rescaled") or []:
            if not (isinstance(item, Mapping) and isinstance(item.get("analysis_id"), str)
                    and isinstance(item.get("basis"), str)):
                raise ValueError(f"validation.yaml's {release_bundle.EFFECT_SCALE_HISTORY} holds a rescaled Analysis "
                                 f"without an analysis_id and basis: {item!r:.120}")
            yield item["analysis_id"], item["basis"]


def _sidecar(bundle: release_bundle.Bundle, name: str) -> list[dict[str, str]]:
    path = bundle.root / name
    if not path.is_file():
        return []
    header, body = release_bundle.read_sidecar_rows(path)
    return [dict(zip(header, row)) for row in body]


def of_bundle(bundle: release_bundle.Bundle) -> dict[str, str]:
    """Each corrected Analysis's codes, space-separated: its source file's repair, then its published corrections in
    order. A code is given once: the Store and a repaired copy can carry the same one (`linear_0_1`)."""
    found: dict[str, dict[str, None]] = {}
    for row in _sidecar(bundle, release_bundle.SOURCE_REPAIRS_SIDECAR):
        found.setdefault(row["analysis_id"], {})[row["repair"]] = None
    for analysis_id, basis in rescaled(bundle):
        found.setdefault(analysis_id, {})[basis] = None
    return {analysis_id: " ".join(codes) for analysis_id, codes in found.items()}


def lifted(bundle: release_bundle.Bundle) -> frozenset[str]:
    """The Analyses whose file was lifted before the build. Their manifest row names the lifted file's build, GRCh38."""
    return frozenset(row["analysis_id"] for row in _sidecar(bundle, release_bundle.SOURCE_LIFTS_SIDECAR))


def excluded(bundle: release_bundle.Bundle) -> dict[str, int]:
    """How many Analyses the Store left out, by the sidecar's reason."""
    return dict(Counter(row["reason"] for row in _sidecar(bundle, release_bundle.EXCLUSIONS_SIDECAR)))


def source_build(row: Mapping[str, Any], was_lifted: bool) -> str | None:
    """`GRCh37` where the Analysis's source gave its positions on it, None otherwise."""
    return LIFTED_FROM if was_lifted or (row.get("source_genome_build") or "").strip() == LIFTED_FROM else None
