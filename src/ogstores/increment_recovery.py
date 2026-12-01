"""Verify and replay an Increment publication marker under the release lock."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from pathlib import Path

from ogstores import directory_exchange, increment, paths, register, run
from ogstores.plan import COMPLETION_PHASE, REGISTER_STEPS

REGISTER_STEP = REGISTER_STEPS[COMPLETION_PHASE]


class IncrementPublicationRefused(register.PublicationError):
    """The staged evidence or a recovery state cannot justify publication."""

def digest(path: Path) -> str:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise IncrementPublicationRefused(f"{path} must be a regular, unlinked publication file")
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()

STEP_RECORD_SUFFIXES = ("build", "complete", "observed-view-check", "splice-plan", "splice")


def step_records_sha256(store_id: str, number: int, root: Path) -> dict[str, str]:
    """The digest of every Step Record the Increment's Stage left, by step name.

    The Stage, prepare and recovery receipts bind all of them, so evidence replaced
    after a valid Stage (an Observed-View payload that now says `passed: false`, say)
    cannot be resumed from, whatever argv and success metadata it kept.
    """
    digests = {}
    for suffix in STEP_RECORD_SUFFIXES:
        path = paths.record_path(store_id, f"increment-{increment.directory_name(number)}-{suffix}", root)
        if os.path.lexists(path):
            check_target(path, root)
            digests[path.stem] = digest(path)
    return digests


def bundle_files(root: Path) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        raise IncrementPublicationRefused(f"{root} must be a real bundle directory")
    files = {}
    for directory, children, names in os.walk(root, onerror=walk_error):
        directory = Path(directory)
        for child in children:
            if (directory / child).is_symlink():
                raise IncrementPublicationRefused(f"{directory / child} is a linked bundle directory")
        for name in names:
            file = directory / name
            files[file.relative_to(root).as_posix()] = digest(file)
    return files

def walk_error(error: OSError) -> None:
    raise error

def work_paths(store_id: str, root: Path) -> tuple[Path, Path]:
    return (
        paths.build_manifest_path(store_id, root),
        paths.build_manifest_sidecar_path(store_id, root),
    )

def prepared_paths(store_id: str, number: int, root: Path, registry: Path) -> tuple[Path, Path]:
    name = f"{store_id}.increment-{increment.directory_name(number)}"
    return registry / ".staging" / name, paths.store_dir(store_id, root) / f".{name}.publication"

def check_target(target: Path, root: Path) -> None:
    paths.require_unlinked_stage_path(target, root)
    paths.require_stage_write_path(target, root)

def copy_file(source: Path, target: Path) -> None:
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=f".{target.name}.") as temp:
        staged = Path(temp) / target.name
        with source.open("rb") as submitted, staged.open("xb") as copied:
            shutil.copyfileobj(submitted, copied)
            copied.flush()
            os.fsync(copied.fileno())
        staged.rename(target)
        run.fsync_dir(target.parent)

def store_inode(path: Path) -> list[int] | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(metadata.st_mode):
        raise IncrementPublicationRefused(f"{path} is not a Store directory")
    return [metadata.st_dev, metadata.st_ino]

def verify_work_only_orphan(marker: dict, store_id: str, root: Path, registry: Path) -> None:
    try:
        _verify_recovery(marker, store_id, root, registry, work_only_orphan=True)
    except (OSError, TypeError, KeyError) as exc:
        raise IncrementPublicationRefused(f"cannot verify the orphaned Increment payload: {exc}") from exc

def _marker_paths(
    marker: dict, store_id: str, root: Path, registry: Path,
) -> tuple[dict, Path, Path, Path]:
    payload = marker["increment"]
    required = {
        "number", "accepted_content_sha256", "staged_bundle", "staged_work", "archive_work",
        "bundle_before", "bundle_after", "work", "register_before", "store_before", "store_after",
        "splice_sha256", "step_records_sha256",
    }
    if (
        not isinstance(payload, dict) or set(payload) != required
        or type(payload["number"]) is not int or not 1 <= payload["number"] <= 9999
        or not marker["archive"] or marker["snapshot"] is not None
        or marker["replaced_store"] != register.ARCHIVE_REPLACED_STORE
        or register.publication_register_step(marker) != REGISTER_STEP
    ):
        raise IncrementPublicationRefused("the Increment publication marker is invalid")
    staged_bundle, staged_work = prepared_paths(store_id, payload["number"], root, registry)
    archive = Path(marker["archive"])
    archive_work = archive / "work"
    if (
        payload["staged_bundle"] != str(staged_bundle) or payload["staged_work"] != str(staged_work)
        or payload["archive_work"] != str(archive_work)
        or marker["bundle_validation"] != str(registry / store_id / "validation.yaml")
    ):
        raise IncrementPublicationRefused("the Increment marker names noncanonical publication paths")
    check_target(staged_bundle, registry)
    for target in (staged_work, archive_work):
        check_target(target, root)
    return payload, staged_bundle, staged_work, archive_work

def _verify_recovery(
    marker: dict, store_id: str, root: Path, registry: Path, *, work_only_orphan: bool = False,
) -> bool:
    payload, staged_bundle, staged_work, archive_work = _marker_paths(marker, store_id, root, registry)
    prepared = staged_work / "prepared.json"
    splice = paths.record_path(store_id, f"increment-{increment.directory_name(payload['number'])}-splice", root)
    check_target(prepared, root)
    check_target(splice, root)
    if run.read_record(prepared) != marker or digest(splice) != payload["splice_sha256"]:
        raise IncrementPublicationRefused("the prepared Increment receipt or splice Step Record changed")
    if payload["step_records_sha256"] != step_records_sha256(store_id, payload["number"], root):
        raise IncrementPublicationRefused("an Increment Step Record changed after it was bound to the publication")
    current_bundle = bundle_files(registry / store_id)
    stored_bundle = None if work_only_orphan and not os.path.lexists(staged_bundle) else bundle_files(staged_bundle)
    before, after = payload["bundle_before"], payload["bundle_after"]
    if current_bundle == before and (stored_bundle == after or stored_bundle is None):
        exchange_pending = True
    elif current_bundle == after and stored_bundle == before:
        exchange_pending = False
    else:
        raise IncrementPublicationRefused("bundle files differ from both recorded publication states")
    if after.get("validation.yaml") != hashlib.sha256(marker["validation_yaml"].encode("utf-8")).hexdigest():
        raise IncrementPublicationRefused("the marker Validation Record differs from the staged bundle")
    live_work = work_paths(store_id, root)
    if not isinstance(payload["work"], dict) or set(payload["work"]) != {file.name for file in live_work}:
        raise IncrementPublicationRefused("the marker does not name both work files")
    work_is_new = []
    for file in live_work:
        hashes = payload["work"][file.name]
        old, new, archived = staged_work / "old" / file.name, staged_work / "new" / file.name, archive_work / file.name
        for target in (file, old, new, archived):
            check_target(target, root)
        current = digest(file)
        work_is_new.append(current != hashes["before"] and current == hashes["after"])
        if (
            current not in (hashes["before"], hashes["after"])
            or digest(old) != hashes["before"] or digest(new) != hashes["after"]
            or (archived.exists() and digest(archived) != hashes["before"])
        ):
            raise IncrementPublicationRefused(f"{file.name} differs from recorded work-file publication states")
    reg = paths.record_path(store_id, REGISTER_STEP, root)
    stored_reg = staged_work / "old" / reg.name
    archived_reg = archive_work.parent / "records" / reg.name
    for file in (reg, stored_reg, archived_reg):
        check_target(file, root)
    register_is_new = digest(reg) != payload["register_before"]
    if (
        (register_is_new and run.read_record(reg) != marker["register_record"])
        or digest(stored_reg) != payload["register_before"]
        or (archived_reg.exists() and digest(archived_reg) != payload["register_before"])
    ):
        raise IncrementPublicationRefused("the completion register differs from recorded publication states")
    store = paths.store_path(store_id, root)
    partial = paths.partial_store_path(store_id, root)
    backup = paths.backup_store_path(store_id, root)
    archived_store = archive_work.parent / store.name
    for target in (store, partial, backup, archived_store):
        check_target(target, root)
    state = tuple(store_inode(target) for target in (store, partial, backup, archived_store))
    old, new = payload["store_before"], payload["store_after"]
    if not old or not new or old == new or state not in (
        (old, new, None, None), (None, new, old, None), (new, None, old, None), (new, None, None, old),
    ):
        raise IncrementPublicationRefused("the Store directories differ from recorded publication states")
    if not exchange_pending and state != (new, None, None, old):
        raise IncrementPublicationRefused("the bundle exchange is ahead of the recorded Store publication")
    if exchange_pending and (any(work_is_new) or register_is_new):
        raise IncrementPublicationRefused("work files or register are ahead of the recorded bundle exchange")
    if work_only_orphan:
        if state != (old, new, None, None) or stored_bundle is not None or archive_work.parent.exists():
            raise IncrementPublicationRefused("the prepared Increment without a folded bundle is not an orphan")
        known = {"old", "new", "prepared.json", f"old/{reg.name}"}
        known.update(f"{version}/{file.name}" for version in ("old", "new") for file in live_work)
        entries = {path.relative_to(staged_work).as_posix() for path in staged_work.rglob("*")}
        if entries != known:
            raise IncrementPublicationRefused("the orphaned prepared Increment contains unexpected entries")
    return exchange_pending

def verify_recovery(marker: dict, store_id: str, root: Path, registry: Path) -> bool:
    """Refuse a third state before register moves anything."""
    try:
        return _verify_recovery(marker, store_id, root, registry)
    except (OSError, TypeError, KeyError) as exc:
        raise IncrementPublicationRefused(f"cannot verify the Increment publication payload: {exc}") from exc

def apply_bundle_and_work(
    marker: dict, store_id: str, root: Path, registry: Path, *, exchange_pending: bool,
) -> None:
    """Finish the atomic bundle exchange and the two recoverable work-file writes."""
    payload, staged_bundle, staged_work, archive_work = _marker_paths(marker, store_id, root, registry)
    if exchange_pending:
        if not directory_exchange.exchange(staged_bundle, registry / store_id):
            raise IncrementPublicationRefused("atomic directory exchange became unavailable; the marker is kept")
        run.fsync_dir(staged_bundle.parent)
        run.fsync_dir(registry)
        run.fault_boundary("increment-bundle-exchanged")
    archive_work.mkdir(exist_ok=True)
    run.fsync_dir(archive_work.parent)
    for name, dest in enumerate(work_paths(store_id, root), 1):
        archived = archive_work / dest.name
        if not archived.exists():
            copy_file(staged_work / "old" / dest.name, archived)
        hashes = payload["work"][dest.name]
        if digest(dest) != hashes["after"]:
            register.write_text_atomically((staged_work / "new" / dest.name).read_text(encoding="utf-8"), dest)
        run.fault_boundary(f"increment-work-{name}-written")
    old_register = paths.record_path(store_id, REGISTER_STEP, root).name
    archived_register = archive_work.parent / "records" / old_register
    if not archived_register.exists():
        copy_file(staged_work / "old" / old_register, archived_register)
