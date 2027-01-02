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

import csv
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ogstores import bundle as release_bundle
from ogstores import record_files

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
        on_it = named.lower() in ("grch37", "hg19")
        return LIFTED_FROM if on_it or row.get("analysis_id") in self.lifted else None


def read(bundle: release_bundle.Bundle) -> Record:
    repairs = {row["analysis_id"]: row["repair"] for row in _sidecar(bundle, release_bundle.SOURCE_REPAIRS_SIDECAR, "analysis_id", "repair")}
    lifted = frozenset(row["analysis_id"] for row in _sidecar(bundle, release_bundle.SOURCE_LIFTS_SIDECAR, "analysis_id"))
    return Record(repairs, release_bundle.governing_rescales(bundle), lifted)


def _sidecar(bundle: release_bundle.Bundle, name: str, *columns: str) -> list[dict[str, str]]:
    path = record_files.stored(bundle.root / name)
    if not path.is_file():
        return []
    try:
        header, body = release_bundle.read_sidecar_rows(path)
    except (OSError, csv.Error) as exc:
        raise ValueError(f"cannot read {name}: {exc}") from exc
    lacking = [column for column in columns if header.count(column) != 1]
    if lacking:
        raise ValueError(f"{name} does not name the column {lacking[0]!r} once")
    return [dict(zip(header, row)) for row in body]


def excluded(bundle: release_bundle.Bundle, left_out: Iterable[Mapping[str, str]]) -> dict[str, int]:
    """How many of `left_out`, the manifest's excluded rows, the sidecar gives each reason for."""
    reasons: dict[str, str] = {}
    for row in _sidecar(bundle, release_bundle.EXCLUSIONS_SIDECAR, "analysis_id", "reason"):
        analysis_id, reason = row["analysis_id"], row["reason"].strip()
        if not analysis_id or not reason or analysis_id in reasons:
            raise ValueError(f"{release_bundle.EXCLUSIONS_SIDECAR}: {analysis_id!r} is named twice, or has no id or reason")
        reasons[analysis_id] = reason
    ids = {(row.get("analysis_id") or "").strip() for row in left_out}
    return dict(Counter(reason for analysis_id, reason in reasons.items() if analysis_id in ids))
