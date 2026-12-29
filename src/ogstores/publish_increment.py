"""Recover, stage and publish an accepted Increment on isolated roots (ADR 0045)."""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ogstores import bundle, engine, increment, paths, register, release, run, runtime
from ogstores.increment_execution import (
    IncrementExecutionRefused, checked_splice_info, completed_stage_handoff, decide_attempt, staged_record_digests,
    increment_lock, preflight_increment, stage_increment, start_afresh,
)
from ogstores.increment_recovery import check_target, digest, prepared_paths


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
        if recovered is None:
            raise IncrementExecutionRefused("the pending Increment marker disappeared during recovery")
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


def _registered_publication(store_id: str, change: increment.Increment, root: Path) -> bool:
    latest = run.read_record(paths.record_path(store_id, "completion-register", root))
    history = (latest or {}).get("increments")
    entry = history[-1] if isinstance(history, list) and history else None
    publication = change.document.get("published")
    return bool(
        latest and latest.get("success") is True and isinstance(entry, dict)
        and entry.get("increment") == change.number and isinstance(publication, dict)
        and publication.get("release_id") and entry.get("release_id") == publication["release_id"]
    )


def _select_increment(store_id: str, number: int | None, root: Path, registry: Path) -> increment.Increment:
    loaded = bundle.load(store_id, registry_root=registry)
    changes = increment.load(loaded)
    previous = next((item for item in reversed(changes) if item.status == "published"), None)
    if number is not None:
        chosen = increment.get(loaded, number)
    else:
        open_changes = [change for change in changes if change.is_open]
        if len(open_changes) == 1:
            chosen = open_changes[0]
        elif not open_changes and previous is not None:
            chosen = previous
        else:
            raise IncrementExecutionRefused(f"{store_id} has no single accepted Increment")
    if previous and chosen.number > previous.number and _registered_publication(store_id, previous, root):
        _clean_increment_stores(store_id, previous.number, root)
    return chosen


def _finish_published(store_id: str, change: increment.Increment, root: Path) -> None:
    if not _registered_publication(store_id, change, root):
        label = increment.directory_name(change.number)
        raise IncrementExecutionRefused(f"the current register does not establish that Increment {label} published")
    _clean_increment_stores(store_id, change.number, root)


def _prepared_handoff(
    store_id: str, change: increment.Increment, root: Path, registry: Path,
) -> tuple[str, dict[str, Any]] | None:
    """Recognise a pending private preparation by its exact acceptance and splice record."""
    prepared_bundle, prepared_work = prepared_paths(store_id, change.number, root, registry)
    for target, boundary in ((prepared_bundle, registry), (prepared_work, root)):
        check_target(target, boundary)
    if not os.path.lexists(prepared_bundle) and not os.path.lexists(prepared_work):
        return None
    receipt_path = prepared_work / "prepared.json"
    check_target(receipt_path, root)
    receipt = run.read_record(receipt_path)
    payload = (receipt or {}).get("increment")
    acceptance = change.document.get("acceptance")
    accepted = acceptance.get("content_sha256") if isinstance(acceptance, dict) else None
    if (
        change.status != "accepted" or not isinstance(accepted, str) or receipt is None
        or receipt.get("store_id") != store_id or not isinstance(payload, dict)
        or payload.get("number") != change.number or payload.get("accepted_content_sha256") != accepted
        or increment.content_sha256(change.root) != accepted
    ):
        raise IncrementExecutionRefused("the prepared Increment does not match the currently accepted Bundle")
    splice = paths.record_path(store_id, f"increment-{increment.directory_name(change.number)}-splice", root)
    check_target(splice, root)
    if payload.get("splice_sha256") != digest(splice):
        raise IncrementExecutionRefused("the prepared Increment names a different splice Step Record")
    record = run.read_record(splice)
    if record is None:
        raise IncrementExecutionRefused("the prepared Increment has no readable splice Step Record")
    checked_splice_info(store_id, root, record)
    return accepted, record


def _dry_run(store_id: str, number: int | None, root: Path, registry: Path, build_workers: int | None = None) -> None:
    marker_path = paths.publication_marker(store_id, root)
    if os.path.lexists(marker_path):
        raise IncrementExecutionRefused(
            f"{store_id} has an interrupted publication at {marker_path}. Rerun without --dry-run to recover it."
        )
    ready = preflight_increment(store_id, number, artifact_root=root, registry_root=registry,
                                build_workers=build_workers)
    name = increment.directory_name(ready.number)
    print(f"publish-increment: {store_id} Increment {name} on {ready.source['release_id']}")
    for step in ready.plan.steps[:-1]:
        # What an interrupted run left decides whether a step reruns, resumes or is reused (#647).
        try:
            attempt = decide_attempt(step, store_id, ready.number, root, ready.engine.commit,
                                     ready.accepted_content_sha256)
        except IncrementExecutionRefused as exc:
            print(f"# refused: {exc}")
        else:
            if attempt.why:
                print(f"# {attempt.why}")
        print(shlex.join(step.argv))
    print(shlex.join(ready.plan.splice_plan_argv))
    print(shlex.join(ready.plan.steps[-1].argv))


def _publish(
    store_id: str, number: int | None, root: Path, registry: Path, private: release.ReleaseLocks,
    held: dict[str, str] | None = None, build_workers: int | None = None,
) -> None:
    from ogstores.increment_publication import publish_increment

    with _release_lock(store_id, root):
        recovered = _recover(store_id, root, registry)
        if recovered is not None and number in (None, recovered):
            print(f"publish-increment: {store_id} Increment {increment.directory_name(recovered)} already published (recovered)")
            return
        change = _select_increment(store_id, number, root, registry)
        number = change.number
        if change.status == "published":
            _finish_published(store_id, change, root)
            print(f"publish-increment: {store_id} Increment {increment.directory_name(number)} already published")
            return
        prepared = _prepared_handoff(store_id, change, root, registry)
        if prepared is None:
            prepared = completed_stage_handoff(store_id, change, root)

    if prepared is None:
        receipt = stage_increment(
            store_id, number, artifact_root=root, registry_root=registry, held_increment_lock=private,
            build_workers=build_workers,
        )
        accepted, splice = receipt.accepted_content_sha256, receipt.records[-1].to_dict()
    else:
        accepted, splice = prepared
    publish_increment(
        store_id, number, artifact_root=root, registry_root=registry,
        accepted_content_sha256=accepted, expected_splice=splice,
        expected_records=staged_record_digests(store_id, number, root), held=held,
    )
    with _release_lock(store_id, root):
        _clean_increment_stores(store_id, number, root)
    print(f"publish-increment: published {store_id} Increment {increment.directory_name(number)}")
    note = (increment.get(bundle.load(store_id, registry_root=registry), number).document.get("published") or {}).get("release_note")
    if note:
        print(f"publish-increment: {note}")


def _held(values: list[str]) -> dict[str, str]:
    held: dict[str, str] = {}
    for value in values:
        path, _, digest = value.rpartition("=")
        if not path or len(digest) != 64:
            raise IncrementExecutionRefused(f"--hold {value!r} is not PATH=SHA256")
        held[path] = digest
    return held


def _workers(value: str) -> int:
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 4096:
        raise argparse.ArgumentTypeError("the build's worker count must be a whole number from 1")
    return int(value)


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
    parser.add_argument(
        "--start-afresh", action="store_true",
        help="set the Increment's interrupted build, completion and check aside, kept, and build again (#647)",
    )
    parser.add_argument(
        "--build-workers", type=_workers, metavar="N",
        help="run the Increment's build at --n-workers N for this run, in place of the published build's; "
             "every other argument stays the published build's, and the Step Record keeps the count used",
    )
    parser.add_argument("--artifact-root", type=Path, default=os.environ.get(paths.ARTIFACT_ROOT_ENV_VAR))
    parser.add_argument("--registry-root", type=Path, default=os.environ.get(run.STAGED_REGISTRY_ROOT_ENV))
    parser.add_argument("--hold", action="append", default=[], metavar="PATH=SHA256",
                        help="a file the publication gate judged the Increment by (its release configs and "
                             "reviewed exclusions), held again under the publication lock before the marker")
    args = parser.parse_args(argv)
    try:
        paths.require_valid_store_id(args.store_id)
        root, registry = paths.staged_roots(args.artifact_root, args.registry_root)
        marker = paths.publication_marker(args.store_id, root)
        paths.require_no_serving_aliases((paths.store_dir(args.store_id, root), registry / args.store_id, marker))
        paths.require_unlinked_stage_path(marker, root)
        paths.require_stage_write_path(marker, root)
        if args.dry_run and args.start_afresh:
            raise ValueError("--start-afresh moves what an interrupted run left, so it does not take --dry-run")
        if args.dry_run:
            _dry_run(args.store_id, args.increment, root, registry, args.build_workers)
        else:
            with increment_lock(args.store_id, root, registry) as private:
                number = args.increment
                if args.start_afresh:
                    number = start_afresh(args.store_id, number, artifact_root=root, registry_root=registry)
                _publish(args.store_id, number, root, registry, private, _held(args.hold), args.build_workers)
    except (ValueError, OSError, register.RegisterError, run.StepExecutionError, runtime.RuntimeGuardError,
            engine.EnginePinError, release.ReleaseInProgressError) as exc:
        print(f"publish-increment: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
