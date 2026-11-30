"""Recover, stage and publish an accepted Increment on isolated roots (ADR 0045)."""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ogstores import bundle, engine, increment, paths, register, release, run, runtime
from ogstores.increment_execution import IncrementExecutionRefused, preflight_increment, stage_increment


@contextmanager
def _release_lock(store_id: str, root: Path) -> Iterator[None]:
    lock_path = paths.release_lock_path(store_id, root)
    paths.require_no_serving_aliases((lock_path,))
    paths.require_unlinked_stage_path(lock_path, root)
    paths.require_stage_write_path(lock_path, root)
    locks = release.ReleaseLocks(root, staged=True)
    locks.acquire(store_id)
    try:
        yield
    finally:
        locks.release(store_id)


def _clean_increment_stores(store_id: str, number: int, root: Path) -> None:
    directory = paths.store_dir(store_id, root) / "increments" / increment.directory_name(number)
    stores = [directory / name for name in ("observed.opengwasdb", "completed.opengwasdb")]
    paths.require_no_serving_aliases(stores)
    for store in stores:
        paths.require_unlinked_stage_path(store, root)
        paths.require_local_stage_links(store, store, writable=True)
        if store.exists() and not store.is_dir():
            raise IncrementExecutionRefused(f"published Increment Store cleanup expected a directory at {store}")
    for store in stores:
        if store.exists():
            shutil.rmtree(store)
            run.fsync_dir(directory)
    if directory.is_dir() and not any(directory.iterdir()):
        directory.rmdir()
        run.fsync_dir(directory.parent)


def _recover(store_id: str, root: Path, registry: Path) -> int | None:
    marker = register.load_publication_marker(store_id, root)
    if marker is None:
        return None
    if "increment" in marker:
        recovered = register.complete_publication(store_id, root, staged_registry=registry)
        number = recovered["increment"]["number"]
        _clean_increment_stores(store_id, number, root)
        return number
    metadata = registry.parent / ".snakemake"
    paths.require_no_serving_aliases((metadata,))
    paths.require_unlinked_stage_path(metadata, registry.parent)
    paths.require_local_stage_links(metadata, metadata, writable=True)
    inv = release.Invocation(stage=True, config={"registry_root": str(registry), "artifact_root": str(root)})
    release.finish_publication(inv, store_id, root)
    return None


def _already_published(store_id: str, number: int, root: Path, registry: Path) -> bool:
    b = bundle.load(store_id, registry_root=registry)
    change = increment.get(b, number)
    if change.status != "published":
        return False
    latest = run.read_record(paths.record_path(store_id, "completion-register", root))
    history = (latest or {}).get("increments")
    entry = history[-1] if isinstance(history, list) and history else None
    publication = change.document.get("published")
    if (
        not latest or latest.get("success") is not True or not isinstance(entry, dict)
        or entry.get("increment") != number or not isinstance(publication, dict)
        or not publication.get("release_id") or entry.get("release_id") != publication["release_id"]
    ):
        raise IncrementExecutionRefused(
            f"the current register does not establish that Increment {increment.directory_name(number)} published"
        )
    _clean_increment_stores(store_id, number, root)
    return True


def _dry_run(store_id: str, number: int | None, root: Path, registry: Path) -> None:
    marker_path = paths.publication_marker(store_id, root)
    if os.path.lexists(marker_path):
        raise IncrementExecutionRefused(
            f"{store_id} has an interrupted publication at {marker_path}. Rerun without --dry-run to recover it."
        )
    ready = preflight_increment(store_id, number, artifact_root=root, registry_root=registry)
    name = increment.directory_name(ready.number)
    print(f"publish-increment: {store_id} Increment {name} on {ready.source['release_id']}")
    for step in ready.plan.steps[:-1]:
        print(shlex.join(step.argv))
    print(shlex.join(ready.plan.splice_plan_argv))
    print(shlex.join(ready.plan.steps[-1].argv))


def _publish(store_id: str, number: int | None, root: Path, registry: Path) -> None:
    from ogstores.increment_publication import publish_increment

    with _release_lock(store_id, root):
        recovered = _recover(store_id, root, registry)
        if recovered is not None and number in (None, recovered):
            print(f"publish-increment: {store_id} Increment {increment.directory_name(recovered)} already published (recovered)")
            return
        if number is not None and _already_published(store_id, number, root, registry):
            print(f"publish-increment: {store_id} Increment {increment.directory_name(number)} already published")
            return

    receipt = stage_increment(store_id, number, artifact_root=root, registry_root=registry)
    publish_increment(
        store_id, receipt.number, artifact_root=root, registry_root=registry,
        accepted_content_sha256=receipt.accepted_content_sha256, expected_splice=receipt.records[-1].to_dict(),
    )
    with _release_lock(store_id, root):
        _clean_increment_stores(store_id, receipt.number, root)
    print(f"publish-increment: published {store_id} Increment {increment.directory_name(receipt.number)}")


def _increment_number(value: str) -> int:
    if not value.isascii() or not value.isdigit() or len(value) > 4 or not 1 <= int(value) <= 9999:
        raise argparse.ArgumentTypeError("the Increment number must be in 1..9999")
    return int(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="publish-increment", description="Publish an accepted Increment on explicit staged roots.",
    )
    parser.add_argument("store_id")
    parser.add_argument("--increment", type=_increment_number)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--artifact-root", type=Path, default=os.environ.get(paths.ARTIFACT_ROOT_ENV_VAR))
    parser.add_argument("--registry-root", type=Path, default=os.environ.get(run.STAGED_REGISTRY_ROOT_ENV))
    args = parser.parse_args(argv)
    try:
        paths.require_valid_store_id(args.store_id)
        root, registry = paths.staged_roots(args.artifact_root, args.registry_root)
        marker = paths.publication_marker(args.store_id, root)
        paths.require_no_serving_aliases((paths.store_dir(args.store_id, root), registry / args.store_id, marker))
        paths.require_unlinked_stage_path(marker, root)
        paths.require_stage_write_path(marker, root)
        command = _dry_run if args.dry_run else _publish
        command(args.store_id, args.increment, root, registry)
    except (ValueError, OSError, register.RegisterError, run.StepExecutionError, runtime.RuntimeGuardError,
            engine.EnginePinError, release.ReleaseInProgressError) as exc:
        print(f"publish-increment: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
