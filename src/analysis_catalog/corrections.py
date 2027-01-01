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
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from ogstores import bundle as release_bundle
from ogstores import increment

#: The build a source's positions were converted from: every listed Store is on GRCh38.
LIFTED_FROM: str = "GRCh37"


@dataclass(frozen=True)
class Record:
    """A bundle's record of its repairs and published corrections, read once. ValueError where it is malformed."""

    #: Each repaired Analysis's repair, by id.
    repairs: Mapping[str, str]
    #: Each (Analysis, basis) of the published effect-scale corrections that govern its current row, oldest first.
    rescaled: tuple[tuple[str, str], ...]
    #: The Analyses whose file was lifted before the build. Their manifest row names the lifted file's build, GRCh38.
    lifted: frozenset[str]

    def codes(self) -> dict[str, str]:
        """Each corrected Analysis's codes, space-separated: its source file's repair, then its published corrections
        in order. A code is given once: the Store and a repaired copy can carry the same one (`linear_0_1`)."""
        found: dict[str, dict[str, None]] = {}
        for analysis_id, code in (*self.repairs.items(), *self.rescaled):
            found.setdefault(analysis_id, {})[code] = None
        return {analysis_id: " ".join(codes) for analysis_id, codes in found.items()}

    def lifted_from(self, row: Mapping[str, Any]) -> str | None:
        """`GRCh37` where the Analysis's source gave its positions on it, None otherwise."""
        named = (row.get("source_assembly") or "").strip() or (row.get("source_genome_build") or "").strip()
        on_it = increment.GENOME_BUILD_ASSEMBLIES.get(named.lower()) == "hg19"
        return LIFTED_FROM if on_it or row.get("analysis_id") in self.lifted else None


def read(bundle: release_bundle.Bundle) -> Record:
    repairs = {row["analysis_id"]: row["repair"] for row in _sidecar(bundle, release_bundle.SOURCE_REPAIRS_SIDECAR)}
    lifted = frozenset(row["analysis_id"] for row in _sidecar(bundle, release_bundle.SOURCE_LIFTS_SIDECAR))
    return Record(repairs, tuple(_rescaled(bundle)), lifted)


def _rescaled(bundle: release_bundle.Bundle) -> Iterator[tuple[str, str]]:
    """A row that an Increment published after a correction is the Increment's: that correction was of the row it
    replaced (`increment.correction_placements`)."""
    record = bundle.validation
    if not (isinstance(record, Mapping) and record.get(release_bundle.EFFECT_SCALE_HISTORY) is not None):
        return
    published, placed = increment.correction_placements(bundle, increment.load(bundle))
    since = increment.row_publications(published)
    for entry, count in placed:
        items = entry.get("rescaled")
        if not isinstance(items, list):
            raise ValueError(f"validation.yaml's {release_bundle.EFFECT_SCALE_HISTORY} holds a correction whose "
                             f"rescaled Analyses are not a list: {items!r:.120}")
        for item in items:
            if not (isinstance(item, Mapping) and isinstance(item.get("analysis_id"), str)
                    and isinstance(item.get("basis"), str)):
                raise ValueError(f"validation.yaml's {release_bundle.EFFECT_SCALE_HISTORY} holds a rescaled Analysis "
                                 f"without an analysis_id and basis: {item!r:.120}")
            if since.get(item["analysis_id"], 0) <= count:
                yield item["analysis_id"], item["basis"]


def _sidecar(bundle: release_bundle.Bundle, name: str) -> list[dict[str, str]]:
    path = bundle.root / name
    if not path.is_file():
        return []
    header, body = release_bundle.read_sidecar_rows(path)
    return [dict(zip(header, row)) for row in body]


def excluded(bundle: release_bundle.Bundle, left_out: Iterable[Mapping[str, str]]) -> dict[str, int]:
    """How many of `left_out`, the manifest's excluded rows, the sidecar gives each reason for."""
    reasons: dict[str, str] = {}
    for row in _sidecar(bundle, release_bundle.EXCLUSIONS_SIDECAR):
        analysis_id, reason = row.get("analysis_id"), (row.get("reason") or "").strip()
        if not analysis_id or not reason or analysis_id in reasons:
            raise ValueError(f"{release_bundle.EXCLUSIONS_SIDECAR}: {analysis_id!r} is named twice, or has no id or reason")
        reasons[analysis_id] = reason
    ids = {(row.get("analysis_id") or "").strip() for row in left_out}
    return dict(Counter(reason for analysis_id, reason in reasons.items() if analysis_id in ids))
