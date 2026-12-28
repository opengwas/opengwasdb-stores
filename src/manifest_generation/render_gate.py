"""Hold an unpublished render to the reviewed decisions now in force before it is published (#643).

One gate with two callers: ``pixi run publish-increment`` and ``pixi run release`` (and
``release-dry``) run this first. An owner's decision made after acceptance, a reviewed
exclusion say, changes no accepted byte, so neither an acceptance's content digest, a splice
plan nor a Snakemake plan can see it. The check ``emit`` and ``bundle-check`` run
(``generation_rules``) refuses such a render here, before anything is written: an accepted
Increment's rows (``increment_freshness``), or a candidate or accepted Store Release's
(``release_freshness``), on a first run, a dry run or a staged retry alike. A render whose
receipt cannot be read is refused too: nothing then shows it current. Only then does the gate
hand over, with the same arguments, to Store Release Build (``ogstores.publish_increment``, or
``workflow/release.py`` for ``release``), which it never imports (ADR 0035): Manifest Generation
decides whether a render is current, Store Release Build how to publish it.

Handed over unchecked, because what is in a Store must be finished or kept, whatever the tables
now say: an interrupted Increment publication (its marker exists), an Increment already
published, ``release --recover-publication`` and ``--resolve-snapshot``, and a built or validated
release, which a forced rebuild rebuilds from its own published rows. An invocation the gate
cannot read is handed over as it is, for Store Release Build to refuse.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Callable, Sequence

from manifest_generation import REPO_ROOT
from ogstores import bundle, increment, paths

#: The routes this gate stands in front of, and what each hands over to.
PUBLISH_INCREMENT, RELEASE = "publish-increment", "release"
ROUTES: tuple[str, ...] = (PUBLISH_INCREMENT, RELEASE)
#: Where the Increment publisher reads its staged registry when ``--registry-root`` is not given.
STAGED_REGISTRY_ROOT_ENV = "OGSTORES_STAGED_REGISTRY_ROOT"
#: ``release``'s targets: a Store Release id, or ``all``.
_RELEASE_TARGET = re.compile(r"^(OGS-\d{5}|all)$")


def _command(route: str, argv: Sequence[str]) -> list[str]:
    if route == PUBLISH_INCREMENT:
        return [sys.executable, "-m", "ogstores.publish_increment", *argv]
    return [sys.executable, str(REPO_ROOT / "workflow" / "release.py"), *argv]


def _exec(route: str, argv: Sequence[str]) -> int:
    command = _command(route, argv)
    os.execv(command[0], command)
    return 1  # not reached


# -- publish-increment -----------------------------------------------------------------------


def increment_stale(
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


def _increment_request(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """The stale rows ``publish-increment argv`` would publish, and ``argv`` for the publisher."""
    parser = argparse.ArgumentParser(
        prog="publish-increment",
        description="Check an accepted Increment is still current, then publish it on explicit staged roots.",
    )
    parser.add_argument("store_id")
    parser.add_argument("--increment", type=int)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--start-afresh", action="store_true")
    # How the Increment's build runs, handed over unchanged: the publisher checks it.
    parser.add_argument("--build-workers")
    parser.add_argument("--artifact-root", type=Path, default=os.environ.get(paths.ARTIFACT_ROOT_ENV_VAR))
    parser.add_argument("--registry-root", type=Path, default=os.environ.get(STAGED_REGISTRY_ROOT_ENV))
    parser.add_argument("--resolution-root", type=Path,
                        help="where kept Resolution Receipts are found (default: OPENGWASDB_RESOLUTION_ROOT, "
                             "else ogstores.yaml)")
    args = parser.parse_args(argv)
    paths.require_valid_store_id(args.store_id)
    stale = increment_stale(args.store_id, args.increment, args.artifact_root, args.registry_root,
                            args.resolution_root)
    forward = _without_resolution_root(argv)
    if not stale:
        for path, sha in sorted(increment_held(
                args.store_id, args.increment, args.artifact_root, args.registry_root).items()):
            forward += ["--hold", f"{path}={sha}"]
    return ([f"{args.store_id}'s accepted Increment: {error}" for error in stale], forward)


def increment_held(
    store_id: str, number: int | None, artifact_root: Path | None, registry_root: Path | None,
) -> dict[str, str]:
    """The files the gate judged the Increment's drops by, for the publisher to hold under its lock (#647)."""
    from manifest_generation.increment_drops import held_files

    if artifact_root is None or registry_root is None or os.path.lexists(paths.publication_marker(store_id, artifact_root)):
        return {}
    loaded = bundle.load(store_id, registry_root=registry_root)
    chosen = increment.open_increment(loaded) if number is None else increment.get(loaded, number)
    return held_files(chosen) if chosen is not None and chosen.is_open else {}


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


# -- release ------------------------------------------------------------------------------------


def release_targets(argv: Sequence[str]) -> tuple[list[str], Path | None] | None:
    """The releases ``release argv`` names (``[]`` for all) and its registry, or ``None`` to check nothing.

    Read as ``ogstores.release.parse_invocation`` reads it, for these words only; anything else is
    left to it. ``None`` for a recovery (``--recover-publication``, ``--resolve-snapshot``), which
    finishes what a Store holds, and for a staged run that names no registry, which it refuses.
    """
    words = list(argv)
    targets: list[str] = []
    config: dict[str, str] = {}
    stage = False
    i = 0
    while i < len(words):
        word = words[i]
        if word in ("--recover-publication",) or word.startswith("--resolve-snapshot"):
            return None
        if word == "--stage":
            stage = True
        elif word in ("-c", "--cores"):
            i += 1
        elif word == "--config" or word.startswith("--config="):
            items = [word.split("=", 1)[1]] if word.startswith("--config=") else []
            while i + 1 < len(words) and "=" in words[i + 1] and not words[i + 1].startswith("-"):
                i += 1
                items.append(words[i])
            for item in items:
                key, _, value = item.partition("=")
                config.setdefault(key, value)
        elif _RELEASE_TARGET.match(word):
            targets.append(word)
        i += 1
    named = config.get("registry_root")
    if stage:
        return ([] if "all" in targets else targets, Path(named)) if named else None
    return [] if "all" in targets else targets, REPO_ROOT / (named or "stores")


def release_stale(argv: Sequence[str], resolution_root: Path | None = None) -> list[str]:
    """Each candidate or accepted release ``release argv`` would build whose rows are stale.

    A built or validated release is history (``release_freshness`` passes it): a forced rebuild
    rebuilds it from its own published rows.
    """
    from manifest_generation.generation_rules import release_freshness

    request = release_targets(argv)
    if request is None:
        return []
    targets, registry = request
    if not registry.is_dir():
        return []
    ids = targets or sorted(d.name for d in registry.iterdir() if (d / "release.yaml").is_file())
    found: list[str] = []
    for store_id in ids:
        if not (registry / store_id / "release.yaml").is_file():
            continue
        try:
            loaded = bundle.load(store_id, registry_root=registry)
        except Exception:  # an unreadable bundle is the release guard's to refuse
            continue
        found += [f"{store_id}: {error}" for error in release_freshness(loaded, resolution_root=resolution_root)]
    return found


# -- the gate -----------------------------------------------------------------------------------


def main(argv: list[str] | None = None, *, hand_over: Callable[[str, Sequence[str]], int] = _exec) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] not in ROUTES:
        print(f"render-gate: the first word is the route, one of {', '.join(ROUTES)}", file=sys.stderr)
        return 2
    route, rest = raw[0], raw[1:]
    try:
        if route == PUBLISH_INCREMENT:
            stale, forward = _increment_request(rest)
        else:
            stale, forward = release_stale(rest), rest
    except (ValueError, OSError, increment.IncrementError) as exc:
        print(f"{route}: {exc}", file=sys.stderr)
        return 1
    if stale:
        print(f"{route}: a render is stale; nothing was written. Render, emit and accept it again:\n  - "
              + "\n  - ".join(stale), file=sys.stderr)
        return 1
    return hand_over(route, forward)


if __name__ == "__main__":
    raise SystemExit(main())
