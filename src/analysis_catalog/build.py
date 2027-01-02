"""Generate the Analysis Catalog from the Release Bundles of a registry (ADR 0039).

`build_catalog` is the one entry point. It reads every registered bundle through
the Release Bundle contract, decides each one under the serving policy, and
publishes a version under `<artifact-root>/catalog/` unless that version is
already there. Its only Store reads are one pinned metadata snapshot per
Store, never association data (ADRs 0023 and 0039, as amended by #616).
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ld_registry.index import IdCollision, resource_rows, resources_root_of
from ld_registry.panels import PanelError
from ld_registry.record import LD_ROOT, InvalidRecords
from ogstores import bundle as release_bundle
from ogstores import licences, paths

from analysis_catalog import ancestry_estimates, coverage, database, descriptions, imputation, publish, report, silhouettes, summary, years
from analysis_catalog.errors import CatalogError
from analysis_catalog.policy import Decision, decide
from analysis_catalog.store_snapshot import StoreSnapshot, read_store_snapshots


@dataclass(frozen=True)
class BuildResult:
    version: str
    # A new version directory was written.
    published: bool
    # `current` was moved to this version.
    repointed: bool
    path: Path
    decisions: tuple[Decision, ...]


def build_catalog(
    registry: Path | str,
    artifact_root: Path | str,
    *,
    staged: bool = False,
    built_at: str | None = None,
    renderer: Callable[[Path], None] = summary.render,
    store_root: Path | str | None = None,
) -> BuildResult:
    """Publish the catalog version for `registry` under `artifact_root`.

    `renderer` writes `summary.html` into the version directory once its other
    files are there. It raises to refuse the build: the version is not promoted
    and `current` stays where it was.

    `store_root` locates the built Stores' per-Analysis tables and defaults to
    the output root for direct fixture builds. The CLI supplies the deployment
    Store Root independently of an output-only override (#616).

    With `staged=True`, both paths are checked against the serving deployment
    and the built-in renderer uses scratch space inside the partial version.
    """
    if staged:
        artifact_root, registry = paths.staged_roots(artifact_root, registry)
        paths.require_local_stage_links(registry, registry)
        publish.require_staged_catalog(artifact_root)
        paths.require_no_serving_aliases((publish.catalog_dir(artifact_root), registry))
    else:
        registry, artifact_root = Path(registry), Path(artifact_root)
    # Tests and direct callers keep their fixture Stores beside the output. The
    # CLI passes the deployment's Store Root explicitly when publishing into a
    # scratch Artifact Root, so output placement cannot hide the source values.
    store_root = artifact_root if store_root is None else Path(store_root)
    if renderer is summary.render:
        summary.quarto_path()
        if staged:
            renderer = summary.render_staged
    # One build at a time per Artifact Root, from reading `current` to promoting: a concurrent
    # update is never superseded by a build that read `current` before it moved (#619 review).
    # The registry is read first: a dirty one refuses before anything is written, the lock included.
    commit = registry_commit(registry)
    with publish.promotion_lock(artifact_root):
        return _build(registry, artifact_root, commit, staged=staged, built_at=built_at, renderer=renderer,
                      store_root=store_root)


def _build(registry: Path, artifact_root: Path, commit: str | None, *, staged: bool, built_at: str | None,
           renderer: Callable[[Path], None], store_root: Path) -> BuildResult:
    coverage.read_again()
    store_ids = registered_store_ids(registry)
    ld_rows = ld_resource_rows(registry)
    # The version is a function of the inputs alone, so a rebuild that finds it
    # returns before reading any manifest row.
    # One pinned snapshot feeds both the version and the rows. A publication
    # replacing the Store between those phases cannot mix two releases (#616).
    store_snapshots = read_store_snapshots(store_ids, store_root)
    drawn = drawings_of(store_snapshots, store_root)
    version = publish.compute_version(
        registry, store_ids, store_snapshots=store_snapshots,
        drawn={name: content for name, (content, _, _) in drawn.items()})
    final = publish.versions_dir(artifact_root) / version
    if final.is_dir():
        try:
            decisions = _recorded_decisions(final)
        except sqlite3.Error as exc:
            raise CatalogError(f"cannot read cached catalog {final / database.DATABASE}: {exc}") from exc
        repointed = publish.current_target(artifact_root) != version
        if repointed:
            publish.require_forward(artifact_root, registry, commit)
            publish.swap_current(artifact_root, version, staged=staged)
        return BuildResult(version, False, repointed, final, decisions)

    publish.require_forward(artifact_root, registry, commit)
    built_at = built_at or datetime.now(timezone.utc).isoformat(timespec="microseconds")
    previous = publish.current_target(artifact_root)
    partial = final.with_name(final.name + publish.PARTIAL_SUFFIX)
    if partial.exists():
        shutil.rmtree(partial)
    partial.mkdir(parents=True)
    try:
        decisions = _write_version(
            partial, registry, store_ids, ld_rows, version=version, built_at=built_at, registry_commit=commit,
            previous=(publish.versions_dir(artifact_root) / previous, previous) if previous else None,
            store_snapshots=store_snapshots,
            drawn={name: (release_id, found) for name, (_, release_id, found) in drawn.items()},
        )
        renderer(partial)
        # The database is written with `synchronous = OFF`, so flush it and every
        # other file before the rename makes the version visible and immutable.
        publish.fsync_tree(partial)
        partial.rename(final)
        publish.fsync_path(final.parent)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    publish.swap_current(artifact_root, version, staged=staged)
    publish.prune(artifact_root)
    return BuildResult(version, True, True, final, decisions)


def _recorded_decisions(version_dir: Path) -> tuple[Decision, ...]:
    """The decisions a published version recorded in its `selection` table."""
    connection = sqlite3.connect(f"file:{version_dir / database.DATABASE}?mode=ro", uri=True)
    try:
        return tuple(
            Decision(store_id, decision, reason)
            for store_id, decision, reason in connection.execute(
                "SELECT store_id, decision, reason FROM selection ORDER BY store_id"
            )
        )
    finally:
        connection.close()


def _write_version(
    directory: Path,
    registry: Path,
    store_ids: list[str],
    ld_rows: list[Mapping],
    *,
    version: str,
    built_at: str,
    registry_commit: str | None,
    previous: tuple[Path, str] | None,
    store_snapshots: Mapping[str, StoreSnapshot],
    drawn: Mapping[str, tuple[str | None, database.Drawing]],
) -> tuple[Decision, ...]:
    path = directory / database.DATABASE
    # Read once for every Store: each row's licence where its cell is the blanket text (#647).
    try:
        tables = licences.load(licences.directory_of_registry(registry))
    except licences.LicenceTableError as exc:
        raise CatalogError(f"cannot read the licence tables: {exc}") from exc
    # Reviewed labels and ancestry mixtures (#696, #698). A row that no longer fits its Analysis refuses the
    # build, so the version being served stays.
    try:
        described = descriptions.load(descriptions.directory_of_registry(registry))
        dated = years.load(years.directory_of_registry(registry))
        dated.check_stores(store_ids)
        estimates = ancestry_estimates.load(ancestry_estimates.directory_of_registry(registry))
        estimates.check_stores(store_ids)
        decisions = database.write_database(
            path,
            (
                decide(
                    release_bundle.load(store_id, registry_root=registry),
                    registry,
                    store_snapshots[store_id],
                    tables,
                    described,
                    dated,
                    estimates,
                )
                for store_id in store_ids
            ),
            version=version, built_at=built_at, registry_commit=registry_commit, ld_rows=ld_rows,
            drawn=drawn,
        )
    except descriptions.DescriptionTableError as exc:
        raise CatalogError(f"the description tables do not fit the registry: {exc}") from exc
    except years.YearTableError as exc:
        raise CatalogError(f"the year tables do not fit the registry: {exc}") from exc
    except ancestry_estimates.AncestryEstimateError as exc:
        raise CatalogError(f"the ancestry estimates do not fit the registry: {exc}") from exc
    change = None
    if previous is not None:
        connection = sqlite3.connect(path)
        try:
            change = report.compare(
                connection, previous[0] / database.DATABASE, previous[1], directory / report.CHANGES_TSV
            )
        finally:
            connection.close()
    database.write_exports(directory)
    (directory / "report.md").write_text(
        report.render(
            list(decisions), version=version, built_at=built_at,
            registry_commit=registry_commit, change=change,
        ),
        encoding="utf-8",
    )
    return decisions


def ld_resource_rows(registry: Path) -> list[Mapping]:
    """The rows of `ld-resources.tsv`, read as the index reads them; any error refuses the build."""
    ld_root = registry / LD_ROOT.name
    try:
        return resource_rows(ld_root, resources_root_of(ld_root))
    except (InvalidRecords, PanelError, IdCollision) as exc:
        raise CatalogError(str(exc)) from exc


def drawings_of(
    snapshots: Mapping[str, StoreSnapshot], store_root: Path
) -> dict[str, tuple[bytes, str | None, database.Drawing]]:
    """Each Store's silhouettes, imputation and coverage files, its release and their rows, where a file is of the
    Store on disk, by `silhouettes/<store_id>`, `imputation/<store_id>` or `coverage/<store_id>`.

    A Store with none, or with one of an earlier release, is left out: its Analyses have none until
    `pixi run silhouettes` runs again. Each file is read once, for the version and the rows alike (#616).
    """
    held = {}
    for store_id, snapshot in snapshots.items():
        for name, kind in (("silhouettes", silhouettes), ("imputation", imputation), ("coverage", coverage)):
            content = kind.read(store_root, store_id)
            try:
                found = kind.current(content, snapshot.manifest, snapshot.analyses)
                if content is not None and found is not None:
                    release_id = json.loads(snapshot.manifest or b"{}").get("release_id")
                    held[f"{name}/{store_id}"] = content, release_id, found
            except ValueError as exc:
                raise CatalogError(f"{kind.path_of(store_root, store_id)}: {exc}") from exc
    return held


def registered_store_ids(registry: Path) -> list[str]:
    """Every `OGS-` directory of the registry: each is a registered Store Release."""
    if not registry.is_dir():
        raise CatalogError(f"registry {registry} is not a directory")
    return sorted(p.name for p in registry.iterdir() if p.is_dir() and paths.is_valid_store_id(p.name))


def registry_commit(registry: Path) -> str | None:
    """The commit the registry is at, or None when it is not in a git repository.

    Refuses when the registry, or the licence (#647) description (#696, #698), year, ancestry estimate or coverage block (#424) tables beside it, have
    uncommitted changes: the recorded commit would then not describe what was read.
    """
    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(registry), *args], capture_output=True, text=True)

    if git("rev-parse", "--is-inside-work-tree").returncode != 0:
        return None
    read = ["."]
    top = git("rev-parse", "--show-toplevel").stdout.strip()
    for module in (licences, descriptions, years, ancestry_estimates):
        tables = module.directory_of_registry(registry).resolve()
        if top and tables.is_relative_to(Path(top).resolve()):
            read.append(str(tables))
    if top and coverage.BLOCKS_TSV.resolve().is_relative_to(Path(top).resolve()):
        read.append(str(coverage.BLOCKS_TSV.parent.resolve()))
    dirty = git("status", "--porcelain", "--untracked-files=all", "--", *read)
    if dirty.returncode != 0:
        raise CatalogError(f"cannot read the git status of {registry}: {dirty.stderr.strip()}")
    if dirty.stdout.strip():
        raise CatalogError(
            f"{registry} has uncommitted changes, so the recorded registry commit would be false; "
            "commit them or build from a clean checkout:\n" + dirty.stdout.rstrip()
        )
    head = git("rev-parse", "HEAD")
    if head.returncode != 0:
        raise CatalogError(f"cannot read the commit of {registry}: {head.stderr.strip()}")
    return head.stdout.strip()
