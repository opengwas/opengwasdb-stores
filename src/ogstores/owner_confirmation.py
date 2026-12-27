"""The mark that makes a review receipt the owner's, so a draft never takes effect (#643).

Both review receipts, ``docs/data/reviewed-producers.json`` and
``docs/data/reviewed-resolvers.json``, mark each review the owner has confirmed with
``confirmed``: ``{"by": <GitHub login>, "at": <YYYY-MM-DD>, "where": <the public comment>}``.
A review without it, or with it incomplete, is refused by the loader, which then names no
engine or comparison at all: a review prepared for the owner is kept out of the receipts
until the owner confirms it. The mark is not part of a resolver review's recorded sha256,
so confirming a review does not change what an Increment already recorded.
"""

from __future__ import annotations

import re
from typing import Any

CONFIRMED: str = "confirmed"
CONFIRMED_KEYS: frozenset[str] = frozenset({"by", "at", "where"})
#: Where an owner's confirmation may be recorded: a public page of the opengwas organisation.
PUBLIC_RECORD = re.compile(r"https://github\.com/opengwas/[^\s]+")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def confirmation_problem(value: Any) -> str | None:
    """``None`` when ``value`` marks a review as the owner's; else why it does not."""
    if not (isinstance(value, dict) and set(value) == CONFIRMED_KEYS
            and all(isinstance(value[key], str) for key in CONFIRMED_KEYS)):
        return f"is not marked as confirmed by the owner ({CONFIRMED} must state exactly {sorted(CONFIRMED_KEYS)})"
    if not value["by"].strip():
        return "is not marked as confirmed by anyone (confirmed.by is empty)"
    if not _DATE.fullmatch(value["at"]):
        return f"is marked as confirmed at {value['at']!r}, which is not a date (YYYY-MM-DD)"
    if not PUBLIC_RECORD.fullmatch(value["where"]):
        return (f"is marked as confirmed at {value['where']!r}, which is not a public record of the owner's "
                "confirmation (https://github.com/opengwas/...)")
    return None
