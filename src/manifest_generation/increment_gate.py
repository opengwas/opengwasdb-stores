"""Hold an accepted Increment to the reviewed decisions now in force before it is published (#643).

``pixi run publish-increment`` runs this first. An owner's decision made after acceptance, a
reviewed exclusion say, changes no accepted byte, so neither the acceptance's content digest
nor the splice plan can see it. The check ``emit`` and ``bundle-check`` run
(``generation_rules.increment_freshness``) refuses such a render here, before anything is
written, on a first run and on a staged retry alike. Only then does it hand over, with the same
arguments, to Store Release Build's publisher (``ogstores.publish_increment``), which it never
imports (ADR 0035): Manifest Generation decides whether a render is current, the publisher how
to publish it.

An interrupted publication whose Store is already swapped (its publication marker exists), and
an Increment already published, are handed over unchecked: what is in the Store must be
finished, whatever the tables now say.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Callable, Sequence

from ogstores import bundle, increment, paths

#: The publisher this gate hands over to, run as its own process.
PUBLISHER = "ogstores.publish_increment"
#: Where the publisher reads its staged registry when ``--registry-root`` is not given.
STAGED_REGISTRY_ROOT_ENV = "OGSTORES_STAGED_REGISTRY_ROOT"


def _exec(argv: Sequence[str]) -> int:
    os.execv(sys.executable, [sys.executable, "-m", PUBLISHER, *argv])
    return 1  # not reached


def stale_reasons(
    store_id: str, number: int | None, artifact_root: Path | None, registry_root: Path | None,
    resolution_root: Path | None,
) -> list[str]:
    """Why the Increment ``publish-increment`` would publish is stale, or ``[]`` to hand it over.

    Nothing is checked where the publisher must finish or refuse on its own: no roots, a
    publication marker (a swapped Store to finish), no single open Increment, or one published.
    """
    from manifest_generation.generation_rules import increment_freshness

    if artifact_root is None or registry_root is None:
        return []
    if os.path.lexists(paths.publication_marker(store_id, artifact_root)):
        return []
    loaded = bundle.load(store_id, registry_root=registry_root)
    chosen = increment.open_increment(loaded) if number is None else increment.get(loaded, number)
    if chosen is None or not chosen.is_open:
        return []
    return increment_freshness(loaded, chosen.number, resolution_root=resolution_root)


def main(argv: list[str] | None = None, *, hand_over: Callable[[Sequence[str]], int] = _exec) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="publish-increment",
        description="Check an accepted Increment is still current, then publish it on explicit staged roots.",
    )
    parser.add_argument("store_id")
    parser.add_argument("--increment", type=int)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--artifact-root", type=Path, default=os.environ.get(paths.ARTIFACT_ROOT_ENV_VAR))
    parser.add_argument("--registry-root", type=Path, default=os.environ.get(STAGED_REGISTRY_ROOT_ENV))
    parser.add_argument("--resolution-root", type=Path,
                        help="where kept Resolution Receipts are found (default: OPENGWASDB_RESOLUTION_ROOT, "
                             "else ogstores.yaml)")
    args = parser.parse_args(raw)
    try:
        paths.require_valid_store_id(args.store_id)
        stale = stale_reasons(args.store_id, args.increment, args.artifact_root, args.registry_root,
                              args.resolution_root)
    except (ValueError, OSError, increment.IncrementError) as exc:
        print(f"publish-increment: {exc}", file=sys.stderr)
        return 1
    if stale:
        print(f"publish-increment: {args.store_id}'s accepted Increment is stale; nothing was written. Render, "
              "emit and accept it again:\n  - " + "\n  - ".join(stale), file=sys.stderr)
        return 1
    return hand_over(_without_resolution_root(raw))


def _without_resolution_root(argv: Sequence[str]) -> list[str]:
    """``argv`` for the publisher, which takes no ``--resolution-root``."""
    out: list[str] = []
    skip = False
    for token in argv:
        if skip:
            skip = False
            continue
        if token == "--resolution-root":
            skip = True
            continue
        if token.startswith("--resolution-root="):
            continue
        out.append(token)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
