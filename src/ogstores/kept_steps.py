"""Which of an Increment's finished steps another engine build may finish and publish (ADR 0045, amendment of 1 Jan 2027).

An Increment's steps run under one engine. When the splice needs a later one, a build and
completion already recorded may be kept only where a review names them: the Store, the Increment,
its accepted content, each step's own Step Record by its sha256, the engine that ran them and the
engine that splices. A review holds only while every record it names is the one on disk: a step run
again leaves the others unkept too. The Observed-View Check, which takes minutes, always runs again
under the splicing engine, so no verdict outlives the Stores it judged. The receipt
`docs/data/reviewed-kept-steps.json` holds those reviews, each with its evidence and the owner's
confirmation. Read whole and strictly: one entry that is not exact names nothing at all.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ogstores import engine, paths

RECEIPT: Path = paths.REPO_ROOT / "docs" / "data" / "reviewed-kept-steps.json"
SCHEMA: str = "ogstores-reviewed-kept-steps-v1"
#: The steps a review may keep. The check, the splice and its plan always run under the splicing engine.
KEEPABLE: frozenset[str] = frozenset({"build", "complete"})
_KEYS: frozenset[str] = frozenset({
    "store_id", "increment", "accepted_content_sha256", "records", "kept_commit", "splice_commit",
    "reviewed", "evidence", engine.CONFIRMED,
})
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")


class KeptStepsError(ValueError):
    """The receipt of kept steps cannot be read, so it keeps none."""


def _stated(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _problem(review: Any) -> str | None:
    if not isinstance(review, dict) or set(review) != _KEYS:
        return f"does not state exactly {sorted(_KEYS)}"
    if problem := engine.confirmation_problem(review[engine.CONFIRMED]):
        return problem
    records, evidence = review["records"], review["evidence"]
    if not (isinstance(records, dict) and records and set(records) <= KEEPABLE):
        return f"does not name the records of some of {sorted(KEEPABLE)}"
    if not all(isinstance(sha, str) and _SHA256.fullmatch(sha) for sha in records.values()):
        return "names a Step Record by something other than its sha256"
    if not (paths.is_valid_store_id(review["store_id"]) and type(review["increment"]) is int and 0 < review["increment"] <= 9999
            and isinstance(review["accepted_content_sha256"], str)
            and _SHA256.fullmatch(review["accepted_content_sha256"])
            and all(isinstance(review[key], str) and _COMMIT.fullmatch(review[key]) for key in ("kept_commit", "splice_commit"))):
        return "does not name a Store, an Increment number, its accepted digest and two full engine commits"
    if not (_stated(review["reviewed"]) and isinstance(evidence, list) and evidence and all(map(_stated, evidence))):
        return "states no review or no evidence"
    return None


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("an object repeats a key")
    return found


def _record_sha256(store_id: str, number: int, phase: str, root: Path | str) -> str | None:
    try:
        return hashlib.sha256(
            paths.record_path(store_id, f"increment-{number:04d}-{phase}", root).read_bytes()).hexdigest()
    except OSError:
        return None


def is_kept(
    store_id: str, number: int, accepted: str, phase: str | None, kept_commit: Any, splice_commit: Any,
    root: Path | str,
) -> bool:
    """Whether a review keeps this Increment's `phase`, run by `kept_commit`, for a splice by
    `splice_commit`: every Step Record the review names is, byte for byte, the one under `root`."""
    if phase not in KEEPABLE:
        return False
    try:
        document = json.loads(RECEIPT.read_text(encoding="utf-8"), object_pairs_hook=_once)
    except (OSError, ValueError) as exc:
        raise KeptStepsError(f"the receipt of kept steps {RECEIPT} cannot be read: {exc}") from exc
    if not (isinstance(document, dict) and set(document) == {"schema", "reviews"} and document["schema"] == SCHEMA
            and isinstance(document["reviews"], list)):
        raise KeptStepsError(f"the receipt of kept steps {RECEIPT} is not a {SCHEMA} document")
    for index, review in enumerate(document["reviews"]):
        if problem := _problem(review):
            raise KeptStepsError(f"the receipt of kept steps {RECEIPT} has a review {index} that {problem}")
    wanted = (store_id, number, accepted, kept_commit, splice_commit)
    return any(
        phase in review["records"] and wanted == tuple(review[key] for key in (
            "store_id", "increment", "accepted_content_sha256", "kept_commit", "splice_commit"))
        and all(_record_sha256(store_id, number, step, root) == sha for step, sha in review["records"].items())
        for review in document["reviews"]
    )


__all__ = ["KEEPABLE", "RECEIPT", "SCHEMA", "KeptStepsError", "is_kept"]
