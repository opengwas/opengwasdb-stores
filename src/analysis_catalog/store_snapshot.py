"""One pinned, single-read metadata snapshot per built Store Release (#616).

The Catalog version and its rows must come from the same bytes. Opening the
Store directory once pins it across a publication's directory replacement;
manifest.json and analyses.tsv are then opened relative to that descriptor and
held in memory for both hashing and parsing. A concurrently changed snapshot is
retried once, then reported to the serving policy as a refusal.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ogstores import paths

CHUNK_SIZE = 1 << 20


@dataclass(frozen=True)
class StoreSnapshot:
    """The only bytes of one Store's two metadata files that a build will use."""

    manifest: bytes | None
    analyses: bytes | None
    error: str | None = None


class _ChangedSnapshot(RuntimeError):
    pass


def _file_signature(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _read_at(directory_fd: int, name: str) -> bytes | None:
    """Read one file below the pinned directory, detecting a concurrent rewrite."""
    try:
        descriptor = os.open(name, os.O_RDONLY, dir_fd=directory_fd)
    except FileNotFoundError:
        return None
    try:
        before = _file_signature(os.fstat(descriptor))
        chunks = []
        while chunk := os.read(descriptor, CHUNK_SIZE):
            chunks.append(chunk)
        after = _file_signature(os.fstat(descriptor))
    finally:
        os.close(descriptor)
    if before != after:
        raise _ChangedSnapshot(f"{name} changed while it was read")
    return b"".join(chunks)


def _read_once(store_id: str, store_root: Path, *, changed: bool = False) -> StoreSnapshot:
    store = paths.store_path(store_id, root=store_root)
    try:
        directory_fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        pending = paths.publication_marker(store_id, root=store_root)
        backup = paths.backup_store_path(store_id, root=store_root)
        if changed or os.path.lexists(pending) or os.path.lexists(backup):
            raise _ChangedSnapshot(
                "live Store is missing while publication is pending or a snapshot change was already detected"
            )
        return StoreSnapshot(None, None)
    try:
        before = os.fstat(directory_fd)
        manifest = _read_at(directory_fd, "manifest.json")
        analyses = _read_at(directory_fd, "analyses.tsv")
        after = os.fstat(directory_fd)
        # A vanished or replaced directory entry changes the directory. Retry
        # the whole snapshot rather than combining different generations.
        if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
            raise _ChangedSnapshot("the Store metadata directory changed while it was read")
        return StoreSnapshot(manifest, analyses)
    finally:
        os.close(directory_fd)


def read_store_snapshot(store_id: str, store_root: Path | str) -> StoreSnapshot:
    """Capture one Store, retrying an inconsistent read once before refusing it."""
    root = Path(store_root)
    error: BaseException | None = None
    changed = False
    for _attempt in range(2):
        try:
            return _read_once(store_id, root, changed=changed)
        except (OSError, _ChangedSnapshot) as exc:
            error = exc
            changed = True
    message = (
        f"Store {store_id}: cannot read a consistent metadata snapshot at "
        f"{paths.store_path(store_id, root=root)} after one retry: {error}"
    )
    return StoreSnapshot(None, None, message)


def read_snapshot_at(store: Path | str) -> StoreSnapshot:
    """Capture the Store Release at `store` itself, such as a staged correction (#626), retrying once.

    The same pinned, single read as `read_store_snapshot`, for a release that
    is not yet at its canonical path. A missing directory is refused.
    """
    path = Path(store)
    error: BaseException | None = None
    for _attempt in range(2):
        try:
            directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            return StoreSnapshot(None, None, f"cannot open the Store Release at {path}: {exc}")
        try:
            before = os.fstat(directory_fd)
            manifest = _read_at(directory_fd, "manifest.json")
            analyses = _read_at(directory_fd, "analyses.tsv")
            after = os.fstat(directory_fd)
            if (before.st_mtime_ns, before.st_ctime_ns) == (after.st_mtime_ns, after.st_ctime_ns):
                return StoreSnapshot(manifest, analyses)
            error = _ChangedSnapshot("the Store metadata directory changed while it was read")
        except (OSError, _ChangedSnapshot) as exc:
            error = exc
        finally:
            os.close(directory_fd)
    return StoreSnapshot(None, None, f"cannot read a consistent metadata snapshot at {path} after one retry: {error}")


def read_store_snapshots(store_ids: list[str], store_root: Path | str) -> dict[str, StoreSnapshot]:
    """Capture every registered Store before computing the Catalog version."""
    return {store_id: read_store_snapshot(store_id, store_root) for store_id in store_ids}
