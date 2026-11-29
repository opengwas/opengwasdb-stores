"""A Y or MT conversion's record, and its keep (opengwasdb#519; ADR 0109).

`opengwasdb ld convert` writes `<prefix>.keep`, the effective keep a Store of that
fileset is built from, and `<prefix>.conversion.json`, whose `provenance` holds the
counts and hashes of what it dropped, `keep_sha256` and `samples_sha256` among them.
The one check that the two agree is here: the recipe (`recipe.require_conversion_matches`)
and the LD panel's block construction (`tools/ld-panel/construct_block.py`) both call it.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


class ConversionRefusal(ValueError):
    """A conversion record that is missing or malformed, or a keep that is not its effective keep."""


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 24), b""):
            digest.update(block)
    return digest.hexdigest()


def effective_keep_provenance(record: Path, keep: Path, keep_sha256: str | None = None) -> dict[str, Any]:
    """The conversion record's `provenance`, once `keep` is shown to be its effective keep.

    `keep_sha256` is `keep`'s hash when the caller has it already; it is taken once, not per call.
    A missing record or keep, a record with no `provenance.keep_sha256`, and a keep whose hash
    differs are each refused, naming both files.
    """
    if not record.is_file():
        raise ConversionRefusal(f"{record}: missing; make it with `opengwasdb ld convert` (ADR 0109)")
    try:
        made = json.loads(record.read_text(encoding="utf-8")).get("provenance")
    except (ValueError, AttributeError) as exc:
        raise ConversionRefusal(f"{record}: not a conversion record: {exc}") from exc
    if not isinstance(made, dict) or not isinstance(made.get("keep_sha256"), str):
        raise ConversionRefusal(f"{record}: records no provenance.keep_sha256")
    if not keep.is_file():
        raise ConversionRefusal(f"{keep}: missing; it is the effective keep {record.name} describes")
    actual = keep_sha256 or sha256_of(keep)
    if actual != made["keep_sha256"]:
        raise ConversionRefusal(
            f"{keep} is not the effective keep of the conversion in {record.name}: sha256 {actual}, "
            f"but it records {made['keep_sha256']}; use the keep that conversion wrote"
        )
    return made
