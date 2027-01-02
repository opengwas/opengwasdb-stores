"""Versions of the catalog under `<artifact-root>/catalog/` (ADR 0039).

```
catalog/
  versions/<version>/      never modified once renamed into place
  versions/<version>.partial/   a build in progress
  current -> versions/<version>
```

A version is a hash of every input the catalog reads plus the builder's own
source, so an unchanged rebuild finds its version already there and writes
nothing. A new version is written under `.partial`, renamed, and only then does
`current` move, atomically, so no reader sees a half-written catalog.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

import ld_registry
from ld_registry.index import resources_root_of
from ld_registry.panels import declaration_files
from ld_registry.record import LD_ROOT
from ogstores import bundle as release_bundle
from ogstores import licences, paths

from analysis_catalog import BUILDER_VERSION, ancestry_estimates, coverage, descriptions, summary, years
from analysis_catalog.errors import CatalogError
from analysis_catalog.policy import POLICY
from analysis_catalog.store_snapshot import StoreSnapshot

KEEP_VERSIONS = 5
PARTIAL_SUFFIX = ".partial"
PACKAGE_DIR = Path(__file__).resolve().parent
OGSTORES_DIR = Path(release_bundle.__file__).resolve().parent
LD_REGISTRY_DIR = Path(ld_registry.__file__).resolve().parent
# The LD Store Registry's records sit beside the Release Bundles in the registry (#537).
LD_DIRNAME = LD_ROOT.name
# Read in pieces, so hashing a manifest never holds more than this of it.
CHUNK_SIZE = 1 << 20


def catalog_dir(root: Path | str) -> Path:
    """`<artifact-root>/catalog`: not a valid `OGS-` id, so it cannot be a Store's directory."""
    return Path(root) / "catalog"


def versions_dir(root: Path | str) -> Path:
    return catalog_dir(root) / "versions"


def _require_real_version(directory: Path) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise paths.StageIsolationError(f"{directory} must be a local version directory")


def require_staged_catalog(root: Path) -> None:
    """Check the publisher's tree before creating a version or moving current."""
    catalog = catalog_dir(root)
    versions = versions_dir(root)
    for directory in (catalog, versions):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise paths.StageIsolationError(f"{directory} must be a local directory")
    if versions.is_dir():
        for directory in versions.iterdir():
            _require_real_version(directory)
    paths.require_local_stage_links(catalog, catalog, writable=True)

    current = catalog / "current"
    if current.is_symlink():
        target = current.resolve()
        if target.parent == versions and target.is_dir() and target.name == current_target(root):
            return
    elif not current.exists():
        return
    raise paths.StageIsolationError(f"{current} must point to a version in {versions}")


def _feed(digest: "hashlib._Hash", label: str, content: bytes | None) -> None:
    # Length-prefixed, so no two sets of inputs hash alike by concatenation.
    name = label.encode("utf-8")
    body = b"\0absent" if content is None else b"\1" + content
    digest.update(len(name).to_bytes(8, "big") + name + len(body).to_bytes(8, "big") + body)


def _feed_file(digest: "hashlib._Hash", label: str, path: Path) -> None:
    """Hash a file as `_feed` would, reading it in `CHUNK_SIZE` pieces.

    A symlink is hashed by its target, so a dangling one hashes as absent.
    """
    name = label.encode("utf-8")
    if not path.is_file():
        _feed(digest, label, None)
        return
    digest.update(len(name).to_bytes(8, "big") + name + (1 + path.stat().st_size).to_bytes(8, "big") + b"\1")
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)


def opengwasdb_identity() -> str:
    """The installed opengwasdb: its distribution version and, when the install records one, its commit."""
    distribution = importlib.metadata.distribution("opengwasdb")
    identity = f"opengwasdb {distribution.version}"
    direct_url = distribution.read_text("direct_url.json")
    if direct_url:
        commit = json.loads(direct_url).get("vcs_info", {}).get("commit_id")
        if commit:
            identity += f" commit {commit}"
    return identity


def _source_files(package: Path) -> list[Path]:
    return sorted(p for p in package.rglob("*.py") if "__pycache__" not in p.parts)


def _feed_tree(digest: "hashlib._Hash", prefix: str, root: Path) -> None:
    """Hash every file and symlink under `root`, in path order, labelled `<prefix>/<relative path>`."""
    for path in sorted(p for p in root.rglob("*") if p.is_file() or p.is_symlink()):
        _feed_file(digest, f"{prefix}/{path.relative_to(root)}", path)


def compute_version(
    registry: Path,
    store_ids: Iterable[str],
    *,
    store_snapshots: Mapping[str, StoreSnapshot] | None = None,
    drawn: Mapping[str, bytes] | None = None,
) -> str:
    """Hash of everything a decision depends on, and the builder that reads it.

    Decisions are a pure function of: the registered store ids; every file of
    every registered Release Bundle directory (`check()` reads them all, so any
    can change a decision); the source of `analysis_catalog` (which includes the
    serving policy), of `ogstores` (`check()`, `Bundle`,
    `partition_membership`) and of `ld_registry` (what a row's values are);
    every file of the LD Store Registry's records (`<registry>/ld/`, #537) and
    every `ld_panel` declaration the panel rows come from; the installed
    opengwasdb, whose reader parses the manifest; the pinned bytes of each
    built Store's metadata snapshots when supplied (#616); every file of the
    licence tables beside the registry (`ogstores.licences`, #647) and of the
    description tables (`analysis_catalog.descriptions`, #696, #698)
    and of the year tables and ancestry estimates (`analysis_catalog.years`, `.ancestry_estimates`, #424); each Store's silhouettes, imputation and coverage files, when they are
    of the Store on disk (`analysis_catalog.silhouettes`, `.imputation`, `.coverage`), and the blocks the last is of; and the summary
    template, which shapes `summary.html`. They are not
    hashed themselves, so no manifest row is read to know the version. The build
    time and the registry commit are left out.
    """
    digest = hashlib.sha256()
    ids = sorted(store_ids)
    _feed(digest, "builder_version", BUILDER_VERSION.encode("utf-8"))
    _feed(digest, "policy", "\n".join(POLICY).encode("utf-8"))
    _feed(digest, "opengwasdb", opengwasdb_identity().encode("utf-8"))
    _feed(digest, "store_ids", "\n".join(ids).encode("utf-8"))
    for name, package in (
        ("analysis_catalog", PACKAGE_DIR), ("ogstores", OGSTORES_DIR), ("ld_registry", LD_REGISTRY_DIR),
    ):
        for source in _source_files(package):
            _feed_file(digest, f"source/{name}/{source.relative_to(package)}", source)
    _feed_file(digest, "summary_template", summary.SOURCE)
    _feed_file(digest, "coverage_blocks", coverage.BLOCKS_TSV)
    _feed_tree(digest, LD_DIRNAME, registry / LD_DIRNAME)
    # The `ld_panel` declarations the panel rows come from (#540), by their resource id.
    panels = resources_root_of(registry / LD_DIRNAME)
    for declaration in declaration_files(panels):
        _feed_file(digest, f"ld_panel/{declaration.parent.name}", declaration)
    # Each row's licence and commercial use where its cell is the blanket text (#647).
    _feed_tree(digest, "licences", licences.directory_of_registry(registry))
    # Reviewed labels and ancestry mixtures (#696, #698).
    _feed_tree(digest, "descriptions", descriptions.directory_of_registry(registry))
    # The year of each publication, study and release (#424).
    _feed_tree(digest, "years", years.directory_of_registry(registry))
    # The ancestry estimates of Stores whose bundles carry none (#424).
    _feed_tree(digest, "ancestry", ancestry_estimates.directory_of_registry(registry))
    for name, content in sorted((drawn or {}).items()):
        _feed(digest, name, content)
    for store_id in ids:
        _feed_tree(digest, store_id, registry / store_id)
        if store_snapshots is not None:
            snapshot = store_snapshots[store_id]
            _feed(digest, f"store-analyses/{store_id}", snapshot.analyses)
            # The table is used only when this physical release is the one the
            # Validation Record served, so its identity is an input too (#616).
            _feed(digest, f"store-manifest/{store_id}", snapshot.manifest)
            if snapshot.error is not None:
                _feed(digest, f"store-snapshot-error/{store_id}", snapshot.error.encode("utf-8"))
    return digest.hexdigest()[:16]


def fsync_path(path: Path) -> None:
    """fsync a file or a directory."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fsync_tree(directory: Path) -> None:
    """fsync every file under `directory`, then `directory` itself."""
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            fsync_path(path)
    fsync_path(directory)


def current_target(root: Path | str) -> str | None:
    """The version `current` names, or None when it is missing or not a symlink."""
    link = catalog_dir(root) / "current"
    if not link.is_symlink():
        return None
    return os.path.basename(os.readlink(link))


def swap_current(root: Path | str, version: str, *, staged: bool = False) -> None:
    """Point `current` at a version atomically: a temporary symlink, then `os.replace`."""
    if staged:
        _require_real_version(versions_dir(root) / version)
    catalog = catalog_dir(root)
    temporary = catalog / f".current.{os.getpid()}.tmp"
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    os.symlink(f"versions/{version}", temporary)
    os.replace(temporary, catalog / "current")
    fsync_path(catalog)


#: The lock every catalogue build holds from reading `current` to promoting its version (#619 review).
PROMOTION_LOCK: str = ".promotion.lock"


@contextlib.contextmanager
def promotion_lock(root: Path | str) -> Iterator[None]:
    """Hold the Artifact Root's catalogue promotion lock; a concurrent build waits here for its turn."""
    import fcntl

    catalog = catalog_dir(root)
    catalog.mkdir(parents=True, exist_ok=True)
    with open(catalog / PROMOTION_LOCK, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def recorded_commit(version_dir: Path) -> str | None:
    """The registry commit a published version records, or None when it records none."""
    try:
        connection = sqlite3.connect(f"file:{version_dir / 'catalog.sqlite'}?mode=ro", uri=True)
        try:
            row = connection.execute("SELECT value FROM catalog_meta WHERE key = 'registry_commit'").fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return None
    return row[0] if row and row[0] else None


def require_forward(root: Path | str, registry: Path, commit: str | None) -> None:
    """Refuse to promote a version built from a registry that lacks what `current` was built from.

    Two builds from two checkouts can race: one after a Store's release lands,
    one from a checkout made before it. Promoting the second would drop the
    first's release from the catalogue. So a version is promoted only when its
    registry commit contains the commit `current` records (`git merge-base
    --is-ancestor`). Without a commit on either side (a registry outside git)
    there is nothing to order, and nothing is checked.
    """
    current = current_target(root)
    if current is None or commit is None:
        return
    then = recorded_commit(versions_dir(root) / current)
    if then is None or then == commit:
        return
    ancestor = subprocess.run(["git", "-C", str(registry), "merge-base", "--is-ancestor", then, commit],
                              capture_output=True, text=True)
    if ancestor.returncode != 0:
        raise CatalogError(
            f"the current catalogue version {current} was built from registry commit {then}, which this registry "
            f"(commit {commit}) does not contain: promoting would drop what that commit published. Build from a "
            "checkout that contains it. Nothing was promoted."
        )


def _built_at(version_dir: Path) -> str:
    try:
        connection = sqlite3.connect(f"file:{version_dir / 'catalog.sqlite'}?mode=ro", uri=True)
        try:
            row = connection.execute("SELECT value FROM catalog_meta WHERE key = 'built_at'").fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return ""
    return row[0] if row and row[0] else ""


def prune(root: Path | str, keep: int = KEEP_VERSIONS) -> list[str]:
    """Remove all but the `keep` most recent versions, never the one `current` names."""
    versions = versions_dir(root)
    names = [p for p in versions.iterdir() if p.is_dir() and not p.name.endswith(PARTIAL_SUFFIX)]
    newest_first = sorted(names, key=lambda p: (_built_at(p), p.name), reverse=True)
    protected = current_target(root)
    removed = []
    for path in newest_first[keep:]:
        if path.name == protected:
            continue
        shutil.rmtree(path)
        removed.append(path.name)
    return removed
