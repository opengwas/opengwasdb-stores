"""An LD Store's provenance, read through `opengwasdb ld info` (ADR 0023).

The engine's command line is the one way this registry looks inside an LD
Store; `ogstores.store_info.run_engine_json` runs it and parses its JSON, with
an injectable runner, so the tests use a recorded output and never a Store.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ld_registry.record import AUTOSOMES, CHROMOSOMES, IMPORTED_MATRIX, lookup
from ogstores.store_info import Runner, run_engine_json

#: Each provenance field of a record, and where `opengwasdb ld info` keeps it.
#: `t_partner`, `counts` and `variants_dropped` are recorded when the Store
#: records them.
PROVENANCE_PATHS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("source_kind", ("source", "kind")),
    ("source_description", ("source", "description")),
    ("source_panel", ("panel", "id")),
    ("ancestry", ("panel", "ancestry")),
    ("n", ("panel", "n")),
    ("k", ("adjustment", "k")),
    ("reference_assembly", ("reference_assembly",)),
    ("format_version", ("format_version",)),
    ("r_scale", ("encoding", "r_scale")),
    ("near_bp", ("near_bp",)),
    ("far_bp", ("far_bp",)),
    ("t_far", ("t_far",)),
    ("t_partner", ("t_partner",)),
    ("n_variants", ("n_variants",)),
    ("ploidy", ("variant_filters", "ploidy")),
    ("pc_check_from", ("adjustment", "pc_check_from")),
    ("cpra_normal_form", ("cpra_normal_form",)),
    ("counts", ("counts",)),
    ("variants_dropped", ("variants_dropped",)),
    ("software", ("software",)),
    ("created_at", ("build", "created_at")),
    ("wall_seconds", ("build", "wall_seconds")),
)
OPTIONAL = frozenset({"t_partner", "ploidy", "pc_check_from", "cpra_normal_form", "counts", "variants_dropped"})
#: An imported matrix's description keys the record leaves in the Store: a conversion's per-chromosome ledger
#: (parts, rows, crossings, losses), which its provenance digest covers, as `source.sha256` is left there.
STORE_ONLY_DESCRIPTION = frozenset({"conversion"})


def ld_info(location: Path | str, runner: Runner | None = None) -> dict[str, Any]:
    """The provenance `opengwasdb ld info <location>` prints."""
    return run_engine_json(["opengwasdb", "ld", "info", str(location)], runner=runner)


def provenance_sha256(info: dict[str, Any]) -> str:
    """The sha256 of the provenance as `ld info` prints it, in canonical JSON (owner, 25 November 2026)."""
    canonical = json.dumps(info, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def engine_provenance_sha256(info: dict[str, Any]) -> str:
    """The Store's own digest (ADR 0106 §4), as the engine computes it (`opengwasdb.ld.format.provenance.
    provenance_sha256`): canonical JSON with its characters as they are, not escaped. `provenance_sha256` escapes
    them, so the two differ wherever the provenance holds a non-ASCII character."""
    canonical = json.dumps(info, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def source_sha256(info: dict[str, Any]) -> Any:
    """The Store's `source.sha256`: each input it read, by name, and that input's sha256; None when absent.

    The one reader of the field (#542): the writer pins a rebuild's inputs from
    it, and the recipe checks a Genotype Store's staged copies against it.
    """
    return lookup(info, "source.sha256")[1]


def pinned_sha256(info: dict[str, Any]) -> Any:
    """What a published Store pins of its inputs, by file name: `source.sha256` (an LD Store's), else a Genotype
    Store's own `filesets` (pgen, psam and pvar) and `inputs`; None when it pins none."""
    recorded = source_sha256(info)
    if isinstance(recorded, dict):
        return recorded
    pinned: dict[str, str] = {}
    for fileset in info.get("filesets") or ():
        for ext in ("pgen", "psam", "pvar"):
            pin = fileset.get(ext) if isinstance(fileset, dict) else None
            if isinstance(pin, dict) and isinstance(pin.get("path"), str) and isinstance(pin.get("sha256"), str):
                pinned[Path(pin["path"]).name] = pin["sha256"]
    for pin in info.get("inputs") or ():
        if isinstance(pin, dict) and isinstance(pin.get("path"), str) and isinstance(pin.get("sha256"), str):
            pinned[Path(pin["path"]).name] = pin["sha256"]
    return pinned or None


def pc_file_sha256(info: dict[str, Any]) -> Any:
    """The digest of the PC File an LD Store read, `adjustment.pc_file.sha256`, which `source.sha256` lacks."""
    return lookup(info, "adjustment.pc_file.sha256")[1]


def record_provenance(info: dict[str, Any]) -> dict[str, Any]:
    """The record's `provenance` section, from `ld info`'s output. A missing value is refused."""
    provenance: dict[str, Any] = {}
    for field, keys in PROVENANCE_PATHS:
        value = lookup(info, ".".join(keys))[1]
        if value is None:
            if field in OPTIONAL:
                continue
            raise ValueError(f"`opengwasdb ld info` records no {'.'.join(keys)} (the record's provenance.{field})")
        provenance[field] = value
    if provenance["source_kind"] == IMPORTED_MATRIX:
        described = import_description(info)
        provenance["source_description"] = {k: v for k, v in described.items() if k not in STORE_ONLY_DESCRIPTION}
    held = chromosome_n(info)
    if held:
        provenance["chromosome_n"] = held
    return provenance


def chromosome_n(info: dict[str, Any]) -> dict[str, Any]:
    """Each chromosome's own n, from a 0.3.0 Genotype Store's `chromosomes.<chromosome>.n` (ADR 0113), in the
    order the registry lists chromosomes; empty for a Store that records none (one n, `panel.n`)."""
    found = info.get("chromosomes")
    if not isinstance(found, dict) or not all(isinstance(v, dict) and "n" in v for v in found.values()):
        return {}
    return {c: found[c]["n"] for c in CHROMOSOMES if c in found} | {c: v["n"] for c, v in found.items() if c not in CHROMOSOMES}


def _unique_description_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for key, value in pairs:
        if key in parsed:
            raise ValueError(f"duplicate key {key!r} in the import description")
        parsed[key] = value
    return parsed


def import_description(info: dict[str, Any]) -> dict[str, Any]:
    """An imported matrix's description, which `ld info` prints as JSON text, as the object it is."""
    description = lookup(info, "source.description")[1]
    try:
        parsed = json.loads(description, object_pairs_hook=_unique_description_keys) if isinstance(description, str) else None
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        raise ValueError(
            f"`opengwasdb ld info`'s source.description is not a JSON object, as an {IMPORTED_MATRIX} source's is "
            "(ogld build-inputs.md §12)"
        )
    return parsed


def chromosomes_of(info: dict[str, Any]) -> list[str] | None:
    """The chromosomes the Store holds, from its own provenance; None for the autosomes, 1 to 22 (an absent field).

    A CPRA matrix import names its chromosomes in its per-chromosome radii.
    A 0.3.0 Genotype Store names them in its `chromosomes` map, an older one in its filesets. Other Stores use the legacy fallback.
    """
    if lookup(info, "source.kind")[1] == IMPORTED_MATRIX and info.get("cpra_normal_form") is not None:
        radii = import_description(info).get("far_bp_by_chromosome")
        if not isinstance(radii, dict) or not radii or not set(radii) <= set(CHROMOSOMES):
            raise ValueError("source.description.far_bp_by_chromosome must name the CPRA import's chromosomes")
        found = [c for c in CHROMOSOMES if c in radii]
        return None if found == list(AUTOSOMES) else found
    held = chromosome_n(info)
    if held:  # a 0.3.0 Genotype Store: its `chromosomes` map is the authority (ADR 0113 D1), not its pgens' names
        found = [c for c in CHROMOSOMES if c in held]
        return None if found == list(AUTOSOMES) else found
    pins = info.get("filesets")
    names: set[str] = set()
    if isinstance(pins, list):
        names = {Path(str(pin.get("pgen", {}).get("path", ""))).stem.removeprefix("chr") for pin in pins if isinstance(pin, dict)}
    if not names & set(CHROMOSOMES):
        names = {*AUTOSOMES, *(lookup(info, "variant_filters.ploidy.chromosomes")[1] or ())}
    found = [c for c in CHROMOSOMES if c in names]
    return None if found == list(AUTOSOMES) else found
