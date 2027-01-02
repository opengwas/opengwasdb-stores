"""Artifact layout for OpenGWASDB Store Releases.

Every path is a pure function of the Store Release id alone, because ADR 0022
made the id the directory name under the artifact root as well as in the
registry. Nothing else in this package constructs an artifact path, so a
completed release can resolve its parent's Store from `derived_from` alone,
with no registry lookup.

    <artifact-root>/OGS-00042/
        generate/               Manifest Generation's working files (#248)
        source/                 acquired or filtered source files
        work/                   checkpoints, scratch
        work/analyses.tsv       derived build manifest: the bundle's analyses.tsv
                                with `exclude_from_build` rows removed
        work/analyses.exclusions.json   audit sidecar naming the dropped rows
        work/sparse_regions.tsv a region-filtered bundle's recorded regions,
                                staged for the build that records them (#459)
        work/not_imputed.json   a bundle's carried not-imputed table, staged for
                                the Hybrid completion it is given to (#618)
        records/<step>.json     one per executed step
        tmp/                    a step's temporary files (TMPDIR), removed by the step
        store.opengwasdb        the Store Release
        store.opengwasdb.partial    transient; renamed into place on success
        store.opengwasdb.admission  the build's Association Admission record;
                                    build evidence, not part of the Store
    <artifact-root>/by-label/   generated symlinks

The build manifest is derived, not authored: `manifest.py` materialises it and
`plan()` points every build-phase command at it, so the builder never sees an
excluded audit row (ADR 0025).

The root itself is deployment configuration, not a Release Bundle fact.
`artifact_root()` resolves it from a workflow config override, then
`OPENGWASDB_ARTIFACT_ROOT`, then the repository's `ogstores.yaml`, then
`DEFAULT_ARTIFACT_ROOT` (issue #126). Every other function here takes the root
as an argument, so a caller that resolves once constructs every path under it.

See docs/spec/store-release-workflow.md and ADR 0022.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Iterable, Mapping

import yaml

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
#: The production Artifact Root, as the tracked `ogstores.yaml` names it: the
#: format-0.4.0 root since #602. `/data/opengwasdb/stores` is the rollback.
DEFAULT_ARTIFACT_ROOT: Path = Path("/data/opengwasdb/stores-0.4.0")
ARTIFACT_ROOT_ENV_VAR: str = "OPENGWASDB_ARTIFACT_ROOT"
SERVING_ARTIFACT_ROOT_ENV = "OPENGWASDB_SERVING_ARTIFACT_ROOT"
SERVING_REGISTRY_ROOT_ENV = "OPENGWASDB_SERVING_REGISTRY_ROOT"
REPO_CONFIG_FILENAME: str = "ogstores.yaml"
STORE_ID_PATTERN: re.Pattern[str] = re.compile(r"\AOGS-\d{5}\Z")
#: Store Release ids retired unused. An id is never reused (ADR 0022), so no
#: bundle takes one of these. #308 retired the ids ADR 0007 reserved for the
#: dbGaP MVP's completed children; #312 retired the two-id UKB-B plan's
#: OGS-00010 and its reserved successors OGS-00030/31.
RETIRED_STORE_IDS: frozenset[str] = frozenset(
    {"OGS-00010", "OGS-00018", "OGS-00019", "OGS-00020", "OGS-00021", "OGS-00030", "OGS-00031"}
)


def is_valid_store_id(store_id: str) -> bool:
    """Return True if `store_id` conforms to the opaque `OGS-` 5-digit format."""
    return bool(isinstance(store_id, str) and STORE_ID_PATTERN.fullmatch(store_id))


def require_valid_store_id(store_id: str) -> str:
    """Return `store_id` if valid; raise ValueError otherwise."""
    if not is_valid_store_id(store_id):
        raise ValueError(
            f"Invalid store_id format {store_id!r}; must match pattern 'OGS-\\d{{5}}' (ADR 0022)"
        )
    return store_id


def repo_config_path(repo_root: Path | str | None = None) -> Path:
    """Path to the repository configuration file (`ogstores.yaml`)."""
    base = Path(repo_root) if repo_root is not None else REPO_ROOT
    return base / REPO_CONFIG_FILENAME


def artifact_root(
    config_override: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
) -> Path:
    """Resolve the artifact root, in precedence order (issue #126).

    1. workflow config override (Snakemake `--config artifact_root=`)
    2. the `OPENGWASDB_ARTIFACT_ROOT` environment variable
    3. the repository configuration file's `artifact_root` key
    4. `DEFAULT_ARTIFACT_ROOT`

    The artifact root is deployment configuration, not a Release Bundle fact:
    a bundle is immutable once accepted, yet the same bundle must be buildable
    on CI, a developer laptop, and the production host. Reading it from a
    bundle would make the bundle non-portable and hardcode one machine's
    filesystem into the master list's `build_command` (issue #123).

    An existing but malformed config file raises rather than silently falling
    back: a wrong root that looks like a right one is the worst outcome.
    """
    if config_override is not None and str(config_override).strip():
        return Path(config_override)

    env_map = os.environ if env is None else env
    env_value = env_map.get(ARTIFACT_ROOT_ENV_VAR)
    if isinstance(env_value, str) and env_value.strip():
        return Path(env_value)

    config_p = repo_config_path(repo_root)
    if config_p.is_file():
        with open(config_p, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if data is not None and not isinstance(data, dict):
            raise ValueError(
                f"Repository config {config_p} must be a YAML mapping carrying "
                f"an 'artifact_root' key"
            )
        if isinstance(data, dict) and "artifact_root" in data:
            value = data["artifact_root"]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"Repository config {config_p} 'artifact_root' must be a "
                    f"non-empty string"
                )
            return Path(value)

    return DEFAULT_ARTIFACT_ROOT


class StageIsolationError(ValueError):
    """An explicit staging operation could not establish isolated paths."""

    def __init__(self, reason: str):
        super().__init__(f"stage isolation: {reason}")


def require_unlinked_stage_path(path: Path, root: Path) -> None:
    """Check a destination below its known root without following symbolic links."""
    if not path.is_relative_to(root):
        raise StageIsolationError(f"writable path {path} is outside {root}")
    parts = path.relative_to(root).parts
    if ".." in parts:
        raise StageIsolationError(f"writable path {path} traverses '..' below {root}")
    entry = root
    for part in parts:
        entry = entry / part
        if entry.is_symlink():
            raise StageIsolationError(f"writable path {path} crosses symbolic link {entry}")


def serving_paths_configured() -> bool:
    return any(name in os.environ for name in (SERVING_ARTIFACT_ROOT_ENV, SERVING_REGISTRY_ROOT_ENV))


def serving_roots() -> tuple[Path, Path] | None:
    """The serving deployment's Artifact Root and registry a staged operation names (#567), or None.

    None when no serving path is configured: the operation is the serving
    deployment's own. Configured, both must be absolute, resolve, and be
    existing directories, or `StageIsolationError` says which is not.
    """
    if not serving_paths_configured():
        return None
    resolved = tuple(_resolve_stage_path(location) for location in _serving_paths())
    for location in resolved:
        if not location.is_dir():
            raise StageIsolationError(f"{location} must be an existing directory")
    return resolved[0], resolved[1]


def _absolute_stage_path(location: str, value: Path | str | None) -> Path:
    if value is None or not Path(value).is_absolute():
        raise StageIsolationError(f"{location} must be an explicit absolute path")
    return Path(value)


def _resolve_stage_path(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise StageIsolationError(f"cannot resolve {path}: {exc}") from exc


def _serving_paths() -> tuple[Path, Path]:
    return (
        _absolute_stage_path(SERVING_ARTIFACT_ROOT_ENV, os.environ.get(SERVING_ARTIFACT_ROOT_ENV)),
        _absolute_stage_path(SERVING_REGISTRY_ROOT_ENV, os.environ.get(SERVING_REGISTRY_ROOT_ENV)),
    )


def _paths_overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def staged_roots(artifact: Path | str | None, registry: Path | str | None) -> tuple[Path, Path]:
    """Resolve both write roots against the serving deployment coordinates (#567)."""
    stage = _resolve_stage_path(_absolute_stage_path("staged Artifact Root", artifact))
    bundles = _resolve_stage_path(_absolute_stage_path("staged registry", registry))
    serving_path, serving_registry = _serving_paths()
    serving = _resolve_stage_path(serving_path)
    serving_bundles = _resolve_stage_path(serving_registry)

    def refuse_overlap(target: Path, protected: Path) -> None:
        if _paths_overlap(target, protected):
            raise StageIsolationError(f"{target} overlaps {protected}")

    # Both registry parents matter when the serving checkout links its stores/ elsewhere.
    # Protect the serving Catalog paths even if its tree or pointer was misrouted.
    serving_catalog = serving / "catalog"
    protected = (
        serving, _resolve_stage_path(serving_registry.parent), serving_bundles.parent,
        _resolve_stage_path(serving_catalog),
        _resolve_stage_path(serving_catalog / "versions"), _resolve_stage_path(serving_catalog / "current"),
    )
    for target in (stage, bundles.parent):
        for location in protected:
            refuse_overlap(target, location)
    refuse_overlap(stage, bundles)
    for location in (serving, serving_bundles, bundles):
        if not location.is_dir():
            raise StageIsolationError(f"{location} must be an existing directory")
    if stage.exists() and not stage.is_dir():
        raise StageIsolationError(f"{stage} must be a directory")
    return stage, bundles


def _child_symlinks(directory: Path) -> Iterable[Path]:
    if directory.is_dir():
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink():
                    yield Path(entry.path)


def _serving_aliases(artifact: Path, registry: Path, checkout: Path) -> Iterable[Path]:
    catalog = artifact / "catalog"
    shared = (
        entry_point_tmp_dir(artifact), artifact / RELEASE_LOCKS_DIRNAME,
        by_label_dir(artifact), by_label_dir(registry), checkout / ".snakemake",
        registry.parent / ".snakemake", catalog, catalog / "versions", catalog / "current", catalog / "silhouettes",
    )
    for directory in dict.fromkeys(shared):
        if directory.is_symlink():
            yield directory
        yield from _child_symlinks(directory)

    # A serving ID can link to a different staged ID. Check the known path
    # boundaries and their immediate entries without descending into Store payloads.
    for root in (artifact, registry):
        for release in root.iterdir():
            if not is_valid_store_id(release.name):
                continue
            if release.is_symlink():
                yield release
            yield from _child_symlinks(release)
            if root == artifact:
                for directory in (
                    records_dir(release.name, root), work_dir(release.name, root), store_path(release.name, root),
                ):
                    yield from _child_symlinks(directory)


def require_no_serving_aliases(destinations: Iterable[Path]) -> None:
    """Refuse serving symlinks into the paths the staged operation can change."""
    artifact, registry = _serving_paths()
    targets = sorted({_resolve_stage_path(path) for path in set(destinations)})
    try:
        aliases = _serving_aliases(
            _resolve_stage_path(artifact), _resolve_stage_path(registry), _resolve_stage_path(registry.parent),
        )
        for alias in aliases:
            resolved = _resolve_stage_path(alias)
            for target in targets:
                if _paths_overlap(target, resolved):
                    raise StageIsolationError(f"{target} overlaps serving path {alias} (resolves to {resolved})")
    except OSError as exc:
        raise StageIsolationError(f"cannot inspect serving paths: {exc}") from exc


def require_stage_path(path: Path, root: Path) -> Path:
    resolved = _resolve_stage_path(path)
    if not resolved.is_relative_to(root):
        raise StageIsolationError(f"{path} resolves outside {root}: {resolved}")
    return resolved


def require_unshared_stage_file(path: Path, metadata: os.stat_result) -> None:
    """Refuse a writable regular file whose inode has another name."""
    if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
        raise StageIsolationError(f"{path} has {metadata.st_nlink} hard links")


def _stage_stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StageIsolationError(f"cannot inspect {path}: {exc}") from exc


def require_stage_write_path(path: Path, root: Path) -> None:
    """Check containment and the inode of an existing staged destination."""
    metadata = _stage_stat(require_stage_path(path, root))
    if metadata is not None:
        require_unshared_stage_file(path, metadata)


def require_local_stage_links(
    tree: Path, root: Path, *, writable: bool = False, read_only: Path | None = None,
) -> None:
    """Check local symlinks and refuse hard links in the writable part of a staged tree."""
    resolved = require_stage_path(tree, root)
    metadata = _stage_stat(resolved)
    if metadata is None:
        return
    if writable:
        require_unshared_stage_file(tree, metadata)
    pending = [(resolved, writable)] if stat.S_ISDIR(metadata.st_mode) else []
    seen: set[tuple[Path, bool]] = set()
    try:
        while pending:
            directory, check_files = pending.pop()
            if (directory, check_files) in seen:
                continue
            seen.add((directory, check_files))
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    check_entry = check_files and path != read_only
                    if entry.is_symlink():
                        target = require_stage_path(path, root)
                        if check_entry and (metadata := _stage_stat(target)) is not None:
                            require_unshared_stage_file(path, metadata)
                            if stat.S_ISDIR(metadata.st_mode):
                                pending.append((target, True))
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append((path, check_entry))
                    elif check_entry:
                        require_unshared_stage_file(path, entry.stat(follow_symlinks=False))
    except OSError as exc:
        raise StageIsolationError(f"cannot inspect {tree}: {exc}") from exc


def require_stage_release_writes(store_id: str, root: Path, registry: Path) -> None:
    """Check release artifacts and its Validation Record. Source is read-only here."""
    artifacts = store_dir(store_id, root)
    require_local_stage_links(artifacts, artifacts, writable=True, read_only=source_dir(store_id, root))
    require_stage_write_path(registry / store_id / "validation.yaml", registry)


def store_dir(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Directory for all artifacts of one Store Release: `<root>/<store_id>`."""
    return Path(root) / store_id


def release_root(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Alias for `store_dir`."""
    return store_dir(store_id, root=root)


def source_dir(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Directory for acquired or filtered source files: `<root>/<store_id>/source`."""
    return store_dir(store_id, root=root) / "source"


def work_dir(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Directory for checkpoints and scratch files: `<root>/<store_id>/work`."""
    return store_dir(store_id, root=root) / "work"


def tmp_dir(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Where a release's steps put temporary files: `<root>/<store_id>/tmp`.

    Beside the Store, so a step's spill never lands on the root filesystem
    (`/tmp`) and a rename out of it stays on one filesystem. It is apart from
    the state the workflow reads back (`work/`, `records/`, the completion
    checkpoint `<store>/.store.opengwasdb.partial.checkpoint`), because a step
    owns what it spills there (#312).
    """
    return store_dir(store_id, root=root) / "tmp"


def entry_point_tmp_dir(root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Where the release entry point's own Snakemake run puts temporary files: `<root>/.tmp`."""
    return Path(root) / ".tmp"


def build_manifest_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Derived build manifest: `<root>/<store_id>/work/analyses.tsv`.

    The bundle's `analyses.tsv` filtered of `exclude_from_build` rows. Every
    build-phase command consumes this path, never the bundle row (ADR 0025).
    """
    return work_dir(store_id, root=root) / "analyses.tsv"


def column_map_path(store_id: str, file: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """A carried Column Map, staged for the release: `<root>/<store_id>/work/column_maps/<file>`.

    Copied from the bundle's `column_maps/<file>` once its bytes match the
    Build Recipe's binding, so a build names a path under the artifact root
    (like the derived build manifest) and the planned argv is the same from any
    checkout.
    """
    return work_dir(store_id, root=root) / "column_maps" / file


def not_imputed_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """A bundle's carried not-imputed table, staged for its completion: `<root>/<store_id>/work/not_imputed.json`.

    Copied from the bundle's `sidecars/not_imputed.json` once its bytes match the
    Build Recipe's binding (`resources.stage_not_imputed`), so a Hybrid completion's
    `--not-imputed` names the same path from any checkout (#618).
    """
    return work_dir(store_id, root=root) / "not_imputed.json"


def besd_file_sets_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """The table of BESD file sets a release's build reads: `<root>/<store_id>/work/besd_file_sets.tsv` (#742).

    Written from the list `release.yaml` records (`besd_sources`), for the reason
    `regions_table_path` is staged: the build names a path the same from any checkout.
    """
    return work_dir(store_id, root=root) / "besd_file_sets.tsv"


def regions_table_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """A bundle's recorded regions, staged for the release: `<root>/<store_id>/work/sparse_regions.tsv`.

    Copied from the bundle's `sidecars/sparse_regions.tsv` when it carries one,
    so the build names a path under the artifact root -- the same from any
    checkout, as the derived build manifest and a staged Column Map are -- and
    the table is an input of the step that reads it (#459). `build-ragged-ssf`
    keeps it in the Store as `regions.tsv`, which completion reads.
    """
    return work_dir(store_id, root=root) / "sparse_regions.tsv"


def build_manifest_sidecar_path(
    store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT
) -> Path:
    """Exclusion audit sidecar: `<root>/<store_id>/work/analyses.exclusions.json`."""
    return work_dir(store_id, root=root) / "analyses.exclusions.json"


def records_dir(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Directory for Step execution record JSON files: `<root>/<store_id>/records`."""
    return store_dir(store_id, root=root) / "records"


def record_path(store_id: str, step: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Path to one Step execution record: `<root>/<store_id>/records/<step>.json`."""
    return records_dir(store_id, root=root) / f"{step}.json"


def store_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Path to the built Store Release artifact: `<root>/<store_id>/store.opengwasdb`."""
    return store_dir(store_id, root=root) / "store.opengwasdb"


def partial_store_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Transient build destination: `<root>/<store_id>/store.opengwasdb.partial`."""
    return store_dir(store_id, root=root) / "store.opengwasdb.partial"


def admission_record_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Where a build writes its Association Admission record (#428, opengwasdb#357).

    `<root>/<store_id>/store.opengwasdb.admission`: named for the Store's final
    path, never the staged `.partial` one, which publication renames and the
    record would not follow. Every builder requires the path (opengwasdb ADR
    0072). The record is build evidence, kept beside the release's step
    records; it is not inside the Store, so publication does not move it and
    the Store Release does not contain it.
    """
    return store_dir(store_id, root=root) / "store.opengwasdb.admission"


def checkpoint_beside(destination: Path) -> Path:
    """Where opengwasdb keeps a checkpointing command's checkpoint: `.<destination name>.checkpoint` beside it."""
    return destination.with_name(f".{destination.name}.checkpoint")


def completion_checkpoint_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Where `complete-dense` keeps its checkpoint while it writes the staged Store (#305).

    opengwasdb's own convention, `.<destination name>.checkpoint` beside the
    destination: `<root>/<store_id>/.store.opengwasdb.partial.checkpoint`.
    """
    return checkpoint_beside(partial_store_path(store_id, root=root))


def completion_start_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """The planned argv a fresh `complete-dense` was started from (#305): `<root>/<store_id>/work/complete.started.json`.

    Written by this workflow before the command can write its checkpoint, so a
    checkpoint is resumed only from the plan that made it.
    """
    return work_dir(store_id, root=root) / "complete.started.json"


# A forced run's copy of the records it may replace, and where a replaced
# release is archived. `<stamp>` is the run's UTC time, `YYYYMMDDTHHMMSSZ`;
# one forced run uses one stamp for both, so they name each other (#195).
FORCE_SNAPSHOT_PREFIX: str = "records.before-force-"
REPLACED_DIRNAME: str = "replaced"


PUBLICATION_MARKER: str = "publication.json"


def publication_marker(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """A pending publication's durable marker: `<root>/<store_id>/publication.json` (#195).

    It exists from the moment `register` commits to publishing until the Store,
    the archive, the Validation Record and `records/register.json` all agree.
    """
    return store_dir(store_id, root=root) / PUBLICATION_MARKER


RELEASE_LOCKS_DIRNAME: str = ".release-locks"


def increment_locks_root(root: Path | str) -> Path:
    """The Artifact Root namespace for the per-Store private Increment locks."""
    return Path(root) / ".increment-runs"


def release_lock_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """A release's run lock: `<root>/.release-locks/<store_id>.lock` (#195).

    It lives outside the release's own directory, so taking it never changes a
    file of the release a refused run promises it did not touch.
    """
    return Path(root) / RELEASE_LOCKS_DIRNAME / f"{store_id}.lock"


def recompletion_root(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """The private Artifact Root a published release is completed again under (`ogstores.recomplete`).

    It is inside the release's own directory, so its Store is published by a rename.
    """
    return work_dir(store_id, root=root) / "recompletion"


def backup_store_path(store_id: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Where a replaced Store waits between swap and archive: `<root>/<store_id>/store.opengwasdb.backup`."""
    return store_dir(store_id, root=root) / "store.opengwasdb.backup"


def force_snapshot_path(
    store_id: str, stamp: str, root: Path | str = DEFAULT_ARTIFACT_ROOT
) -> Path:
    """A forced run's records snapshot: `<root>/<store_id>/records.before-force-<stamp>`."""
    return store_dir(store_id, root=root) / f"{FORCE_SNAPSHOT_PREFIX}{stamp}"


def replaced_dir(store_id: str, stamp: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Archive of the release a forced run replaced: `<root>/<store_id>/replaced/<stamp>`."""
    return store_dir(store_id, root=root) / REPLACED_DIRNAME / stamp


def by_label_dir(root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Directory for generated by-label symlinks: `<root>/by-label`."""
    return Path(root) / "by-label"


def by_label_link(
    store_id: str, label: str, root: Path | str = DEFAULT_ARTIFACT_ROOT
) -> Path:
    """Path to a label symlink under the artifact root: `<root>/by-label/<label>`."""
    return by_label_dir(root=root) / label


def parent_store_path(derived_from: str, root: Path | str = DEFAULT_ARTIFACT_ROOT) -> Path:
    """Path to a parent release's Store: `<root>/<derived_from>/store.opengwasdb`."""
    return store_path(derived_from, root=root)


__all__ = [
    "ARTIFACT_ROOT_ENV_VAR",
    "DEFAULT_ARTIFACT_ROOT",
    "FORCE_SNAPSHOT_PREFIX",
    "PUBLICATION_MARKER",
    "RELEASE_LOCKS_DIRNAME",
    "REPLACED_DIRNAME",
    "REPO_CONFIG_FILENAME",
    "REPO_ROOT",
    "RETIRED_STORE_IDS",
    "STORE_ID_PATTERN",
    "admission_record_path",
    "artifact_root",
    "backup_store_path",
    "build_manifest_path",
    "build_manifest_sidecar_path",
    "by_label_dir",
    "by_label_link",
    "completion_checkpoint_path",
    "completion_start_path",
    "force_snapshot_path",
    "is_valid_store_id",
    "parent_store_path",
    "partial_store_path",
    "publication_marker",
    "record_path",
    "records_dir",
    "besd_file_sets_path",
    "regions_table_path",
    "not_imputed_path",
    "increment_locks_root",
    "release_lock_path",
    "release_root",
    "replaced_dir",
    "repo_config_path",
    "require_valid_store_id",
    "source_dir",
    "store_dir",
    "store_path",
    "work_dir",
]
