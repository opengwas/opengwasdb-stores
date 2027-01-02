"""Run-time verification of declared Indexed Variant Subtests (stores #209).

`plan()` stays pure: it never opens a Reference Resource or a variant list. This
module is the run-time counterpart the release entry point (`ogstores.release`)
and the Snakefile's `onstart` hook call before a run that declares Indexed
Variant Subsets. It does two things, both before any expensive work:

* **Runtime capability.** The declared step runs `opengwasdb
  build-indexed-subset`, which the repository's pinned current-format runtime
  provides (first shipped in opengwas/opengwasdb#264, revision `4819a2ee`; the
  pin adopted by stores#218 is a descendant). The capability is still probed
  before a subset-declaring run: if the resolved `opengwasdb` does not provide
  the subcommand, the run is refused with the required capability and the
  reason, rather than failing hours into a build.

* **Maintained input.** A declaration names a `resource_id`; this resolves
  `resources/reference-resources/<resource_id>/resource.yaml` in the
  repository that holds the release's registry, beside its `stores/` (stores
  #333), and requires the
  declaration's `reference_assembly`, `variant_list` and optional `checksum` to
  agree with it, then hashes the list and checks its declared sha256, byte size
  and row count. The exhaustive canonical-ALID and duplicate check remains the
  maintained resource's own verifier (for `hapmap3-hg38`, the sibling
  `verify_hm3_resource.py`); this is the cheap guard the registry can run
  without opening a Store.

It also re-hashes the Column Map a bundle carries against its Build Recipe's
binding before a build (#292): `column_maps/<file>` must still have the bound
sha256, or the run is refused naming the map, and `stage_column_map` copies the
verified bytes to the path `plan()` passes as `--column-map`.

It also holds the capability guard of the Observed-View Check (stores #306): a
release that completes its own Store is refused on a runtime without
`opengwasdb check-observed-view`, before anything is written.

And it stages a region-filtered bundle's recorded regions and guards the runtime
that builds the Store holding them (stores #459, opengwas/opengwasdb#430):
`plan()` names `<artifact root>/<id>/work/sparse_regions.tsv`, this copies the
bundle's `sidecars/sparse_regions.tsv` there byte for byte, a run restages a copy
whose bytes have drifted, and a Ragged build that would be given `--regions` is
refused on a runtime whose `build-ragged-ssf` does not take the flag -- before
anything is written.

See docs/adr/0034-indexed-variant-subsets-in-release-planning.md,
docs/adr/0037-reference-completion-replaces-its-store.md and
docs/spec/store-release-workflow.md.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml

from ogstores import bundle as bundle_module
from ogstores import besd_sources, paths, record_files, run
from ogstores.plan import (
    INDEXED_SUBSET_COMMAND,
    OBSERVED_VIEW_CHECK_COMMAND,
    RAGGED_SSF_COMMAND,
    REGIONS_FLAG,
    IndexedSubsetDeclaration,
    indexed_subset_declarations,
    needs_besd_file_sets,
    needs_recorded_regions,
)


class ReferenceResourceError(RuntimeError):
    """A declared subset's maintained Reference Resource is not the one used."""


class ColumnMapChecksumError(ReferenceResourceError):
    """A bundle's carried Column Map no longer has the checksum its Build Recipe binds."""


class IndexedSubsetRuntimeError(RuntimeError):
    """A declared subset needs an opengwasdb runtime this environment lacks."""


class ObservedViewCheckRuntimeError(RuntimeError):
    """A single-id completion needs an opengwasdb runtime that has the Observed-View Check."""


class BesdFileSetsRuntimeError(RuntimeError):
    """A build of several BESD file sets needs an opengwasdb that takes `--file-sets`."""


class RegionsTableRuntimeError(RuntimeError):
    """A Ragged build that records its regions needs an opengwasdb that takes `--regions`."""


#: Where the maintained Reference Resources are declared, relative to the repository root.
REFERENCE_RESOURCES_DIR = Path("resources", "reference-resources")
#: Each one's declaration, in its own directory under `REFERENCE_RESOURCES_DIR`.
DECLARATION_FILENAME = "resource.yaml"


def _resource_declaration_path(
    resource_id: str, repo_root: Path | str | None = None
) -> Path:
    repo = Path(repo_root) if repo_root is not None else paths.REPO_ROOT
    return repo / REFERENCE_RESOURCES_DIR / resource_id / DECLARATION_FILENAME


def load_resource_declaration(
    resource_id: str, repo_root: Path | str | None = None
) -> dict[str, Any]:
    """Load one maintained Reference Resource declaration, or refuse loudly."""
    declaration_path = _resource_declaration_path(resource_id, repo_root)
    if not declaration_path.is_file():
        raise ReferenceResourceError(
            f"resource_id {resource_id!r} names no maintained Reference Resource: "
            f"{declaration_path} does not exist"
        )
    try:
        document = yaml.safe_load(declaration_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ReferenceResourceError(
            f"{declaration_path}: not valid YAML: {exc}"
        ) from exc
    if not isinstance(document, dict):
        raise ReferenceResourceError(
            f"{declaration_path}: declaration is not a mapping"
        )
    return document


def sha256_file(path: Path) -> str:
    """The sha256 of a file's bytes, read in 1 MiB blocks: the registry's one streaming file digest."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _count_nonblank_lines(path: Path) -> int:
    count = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                count += 1
    return count


def verify_variant_list_resource(
    declaration: IndexedSubsetDeclaration,
    repo_root: Path | str | None = None,
) -> None:
    """Require the declared variant list to be the maintained resource's list.

    Reads the resource declaration and hashes the list; opens no Store and no
    association data. Every mismatch is a refusal, never a silent substitution.
    """
    document = load_resource_declaration(declaration.resource_id, repo_root)

    kind = document.get("kind")
    if kind != "variant_list":
        raise ReferenceResourceError(
            f"Indexed Variant Subset {declaration.name!r} names resource_id "
            f"{declaration.resource_id!r}, whose kind is {kind!r}, not 'variant_list'"
        )
    genome_build = document.get("genome_build")
    if genome_build != declaration.reference_assembly:
        raise ReferenceResourceError(
            f"Indexed Variant Subset {declaration.name!r} declares reference_assembly "
            f"{declaration.reference_assembly!r}, but resource_id "
            f"{declaration.resource_id!r} records genome_build {genome_build!r}"
        )
    declared_location = document.get("location")
    if not isinstance(declared_location, str) or Path(declared_location) != declaration.variant_list:
        raise ReferenceResourceError(
            f"Indexed Variant Subset {declaration.name!r} declares variant_list "
            f"{str(declaration.variant_list)!r}, but resource_id "
            f"{declaration.resource_id!r} records location {declared_location!r}"
        )

    if not declaration.variant_list.is_file():
        raise ReferenceResourceError(
            f"Indexed Variant Subset {declaration.name!r}: maintained variant list "
            f"not found: {declaration.variant_list}"
        )

    checksums = document.get("checksums")
    if not isinstance(checksums, Mapping):
        raise ReferenceResourceError(
            f"{_resource_declaration_path(declaration.resource_id, repo_root)}: "
            "declaration has no 'checksums' mapping"
        )
    expected_sha256 = checksums.get("cpra_sha256")
    if not isinstance(expected_sha256, str) or not expected_sha256:
        raise ReferenceResourceError(
            f"resource_id {declaration.resource_id!r} declares no checksums.cpra_sha256"
        )
    if (
        declaration.checksum is not None
        and declaration.checksum.lower() != expected_sha256.lower()
    ):
        raise ReferenceResourceError(
            f"Indexed Variant Subset {declaration.name!r} declares checksum "
            f"{declaration.checksum!r}, but resource_id {declaration.resource_id!r} "
            f"records checksums.cpra_sha256 {expected_sha256!r}"
        )

    actual_sha256 = sha256_file(declaration.variant_list)
    if actual_sha256 != expected_sha256.lower():
        raise ReferenceResourceError(
            f"Indexed Variant Subset {declaration.name!r}: {declaration.variant_list} "
            f"SHA-256 mismatch: maintained resource declares {expected_sha256}, "
            f"actual {actual_sha256}"
        )

    expected_bytes = checksums.get("cpra_bytes")
    if isinstance(expected_bytes, int) and declaration.variant_list.stat().st_size != expected_bytes:
        raise ReferenceResourceError(
            f"Indexed Variant Subset {declaration.name!r}: {declaration.variant_list} "
            f"byte size mismatch: maintained resource declares {expected_bytes}, "
            f"actual {declaration.variant_list.stat().st_size}"
        )

    expected_rows = document.get("row_count")
    if isinstance(expected_rows, int):
        actual_rows = _count_nonblank_lines(declaration.variant_list)
        if actual_rows != expected_rows:
            raise ReferenceResourceError(
                f"Indexed Variant Subset {declaration.name!r}: {declaration.variant_list} "
                f"row count mismatch: maintained resource declares {expected_rows}, "
                f"actual {actual_rows}"
            )


def probe_opengwasdb_subset_capability(executable: str | None = None) -> bool:
    """Return True when `opengwasdb` provides the `build-indexed-subset` command."""
    return _probe_command(INDEXED_SUBSET_COMMAND, executable)


def probe_opengwasdb_observed_view_capability(executable: str | None = None) -> bool:
    """Return True when `opengwasdb` provides the `check-observed-view` command."""
    return _probe_command(OBSERVED_VIEW_CHECK_COMMAND, executable)


def probe_opengwasdb_regions_capability(executable: str | None = None) -> bool:
    """Return True when `opengwasdb build-ragged-ssf --help` lists `--regions` (#459).

    A flag, not a subcommand: opengwas/opengwasdb#430 added it to the command
    the repository already runs, and a runtime without it would refuse a
    bundle's table only once the build had started reading it.
    """
    return _probe_flag(RAGGED_SSF_COMMAND, REGIONS_FLAG, executable)


#: The help a probe asks for: `TERM=dumb` and `NO_COLOR` for no styling, typer's
#: own switch for the terminal it forces when `GITHUB_ACTIONS` is set, and a wide
#: `COLUMNS` so no option or description cell is truncated. A help drawn for a
#: terminal is not a help a machine can read: under `GITHUB_ACTIONS` the engine
#: prints the option as `ESC[1;36m-ESC[0mESC[1;36m-regionsESC[0m`, which no plain
#: match finds, and CI then refused every release whose build records regions
#: (#459, run 43059062259).
PROBE_HELP_ENV: dict[str, str] = {
    "TERM": "dumb",
    "NO_COLOR": "1",
    "_TYPER_FORCE_DISABLE_TERMINAL": "1",
    "COLUMNS": "400",
}
#: Variables that force colour on by being *set* -- `FORCE_COLOR=0` and
#: `PY_COLORS=0` count -- so the probe drops them rather than overriding them.
PROBE_HELP_ENV_UNSET: tuple[str, ...] = ("FORCE_COLOR", "PY_COLORS", "GITHUB_ACTIONS", "CI")

#: An ANSI escape sequence: what a help drawn for a terminal wraps an option in.
_ANSI_RE: re.Pattern[str] = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _probe_env() -> dict[str, str]:
    """The environment a help probe runs in: ours, asking for plain unwrapped output."""
    env = {key: value for key, value in os.environ.items() if key not in PROBE_HELP_ENV_UNSET}
    env.update(PROBE_HELP_ENV)
    return env


def _plain_help(text: str) -> str:
    """`text` with any styling removed: a probe reads what a help says, not how it is drawn."""
    return _ANSI_RE.sub("", text)


def _help_lists_flag(help_text: str, flag: str) -> bool:
    """Whether a help text lists `--flag` as an option of its own, styled or not."""
    return re.search(rf"(?<![\w-])--{re.escape(flag)}(?![\w-])", _plain_help(help_text)) is not None


def _probe_help(command: str, executable: str | None) -> str | None:
    """`opengwasdb <command> --help`'s output, plain, or None when the command is not there.

    One probe for both shapes: a subcommand's presence is its help exiting
    cleanly, and a flag's presence is whether that help lists it. The text is
    returned unstyled, so a matching flag cannot depend on the host's terminal
    settings (`PROBE_HELP_ENV`, `_plain_help`).
    """
    resolved = executable if executable is not None else run.get_opengwasdb_executable()
    if not resolved or resolved == run.UNAVAILABLE:
        return None
    try:
        result = subprocess.run(
            [str(resolved), command, "--help"],
            capture_output=True,
            text=True,
            timeout=60,
            env=_probe_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return _plain_help(f"{result.stdout}\n{result.stderr}")


def _probe_command(command: str, executable: str | None) -> bool:
    return _probe_help(command, executable) is not None


def _probe_flag(command: str, flag: str, executable: str | None) -> bool:
    help_text = _probe_help(command, executable)
    if help_text is None:
        return False
    return _help_lists_flag(help_text, flag)


def verify_indexed_subsets_for_releases(
    scheduled: Iterable[tuple[str, str]],
    *,
    registry_root: Path | str,
    repo_root: Path | str | None = None,
    executable: str | None = None,
) -> None:
    """Refuse a run that declares subsets without a capable runtime or valid list.

    `scheduled` is the Snakemake dry run's `[(artifact_root, store_id)]`. A run
    with no declared subset returns immediately, so a no-declaration release is
    never gated on the runtime version (stores #209).

    A bundle's `resource_id` names a maintained resource of the repository that
    holds the bundle, so `repo_root` defaults to `registry_root`'s parent, not
    to the checkout whose code runs (stores #333).
    """
    if repo_root is None:
        repo_root = Path(registry_root).absolute().parent
    declarations_by_store: list[tuple[str, list[IndexedSubsetDeclaration]]] = []
    for _root, store_id in scheduled:
        loaded = bundle_module.load(store_id, registry_root=registry_root)
        try:
            declarations = indexed_subset_declarations(loaded)
        except ValueError as exc:
            raise ReferenceResourceError(f"Release {store_id}: {exc}") from exc
        if declarations:
            declarations_by_store.append((store_id, declarations))
    if not declarations_by_store:
        return

    resolved = executable if executable is not None else run.get_opengwasdb_executable()
    if not probe_opengwasdb_subset_capability(resolved):
        names = ", ".join(store_id for store_id, _ in declarations_by_store)
        raise IndexedSubsetRuntimeError(
            f"Release(s) {names} declare an Indexed Variant Subset, which needs an "
            "opengwasdb runtime providing `build-indexed-subset` "
            "(opengwas/opengwasdb#264, revision 4819a2ee or later). The resolved "
            f"opengwasdb is {resolved!r}. That capability is part of the repository's "
            "pinned current-format runtime (stores#218, coordinating stores#197); install "
            "the tracked lock with `pixi install` and re-run rather than substituting an "
            "executable on PATH."
        )

    for store_id, declarations in declarations_by_store:
        for declaration in declarations:
            try:
                verify_variant_list_resource(declaration, repo_root=repo_root)
            except ReferenceResourceError as exc:
                raise ReferenceResourceError(
                    f"Release {store_id}: {exc}"
                ) from exc


def verify_column_map(loaded: bundle_module.Bundle) -> Path | None:
    """The carried Column Map's path once its bytes match the binding; ``None`` when none is carried.

    A built-in map is carried nowhere, so there is nothing to re-hash: its
    checksum is the pinned package's, which `bundle.check()` compared.
    """
    try:
        binding = bundle_module.column_map_binding(loaded.build)
    except ValueError as exc:
        raise ColumnMapChecksumError(f"Release {loaded.store_id}: {exc}") from exc
    if binding is None or binding.file is None:
        return None
    path = Path(loaded.root) / bundle_module.column_map_path(binding.file)
    if not path.is_file() or path.is_symlink():
        raise ColumnMapChecksumError(
            f"Release {loaded.store_id}: Column Map {binding.name!r} is bound to "
            f"{bundle_module.column_map_path(binding.file)}, which the bundle does not carry "
            "as a regular file"
        )
    actual = sha256_file(path)
    if actual != binding.sha256:
        raise ColumnMapChecksumError(
            f"Release {loaded.store_id}: Column Map {binding.name!r} "
            f"({bundle_module.column_map_path(binding.file)}) has sha256 {actual}, but "
            f"build.yaml binds {binding.sha256}; a build never reads a map that is not the "
            "one its Resolution Records were made with"
        )
    return path


def verify_staged_column_map(
    loaded: bundle_module.Bundle, artifact_root: Path | str, inputs: Iterable[Path | str]
) -> None:
    """Refuse a build step whose staged Column Map no longer has the bound checksum.

    Snakemake treats an existing staged copy as up to date, so a resumed or
    retried build could read a copy changed since it was staged. A step that
    lists the staged map among its inputs is checked here, immediately before
    it runs: the bytes it will read must be the binding's (#292).
    """
    binding = bundle_module.column_map_binding(loaded.build)
    if binding is None or binding.file is None:
        return
    staged = paths.column_map_path(loaded.store_id, binding.file, root=artifact_root)
    if staged not in {Path(item) for item in inputs}:
        return
    actual = sha256_file(staged) if staged.is_file() and not staged.is_symlink() else None
    if actual != binding.sha256:
        raise ColumnMapChecksumError(
            f"Release {loaded.store_id}: the staged Column Map {binding.name!r} ({staged}) "
            f"{'has sha256 ' + actual if actual else 'is not a regular file'}, but build.yaml binds "
            f"{binding.sha256}; delete it to stage the bundle's copy again"
        )


def verify_column_maps_for_releases(
    scheduled: Iterable[tuple[str, str]], *, registry_root: Path | str
) -> None:
    """Refuse a run whose scheduled bundle carries a Column Map that is not the one it binds.

    `scheduled` is the Snakemake dry run's `[(artifact_root, store_id)]`. A
    release with no carried map returns at once (#292).
    """
    for _root, store_id in scheduled:
        verify_column_map(bundle_module.load(store_id, registry_root=registry_root))


def _stage_file(
    source: Path,
    destination: Path | str,
    *,
    expected: str,
    refusal: Callable[[], Exception],
) -> Path:
    """Copy `source`'s text, unzipped, to `destination` byte for byte, or raise what `refusal` builds (#292, #459).

    The one staging operation behind a carried Column Map and a bundle's
    recorded regions: the bytes are written to a partial file beside the
    destination, checked against `expected` and against the source again, and
    only then moved into place, so a reader never sees a half-written copy and a
    source that changed while it was staged is refused by name.
    """
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.partial")
    temporary.write_bytes(record_files.read_bytes(source))
    if sha256_file(temporary) != expected or record_files.sha256(source) != expected:
        temporary.unlink()
        raise refusal()
    temporary.replace(destination)
    return destination


def stage_column_map(loaded: bundle_module.Bundle, destination: Path | str) -> Path:
    """Copy the verified carried map to `destination`, the path `plan()` passes to the build.

    The bytes are re-hashed here, at the moment of the copy, so a map edited
    after the run's check is still refused by name.
    """
    source = verify_column_map(loaded)
    if source is None:
        raise ColumnMapChecksumError(f"Release {loaded.store_id} binds no carried Column Map to stage")
    binding = bundle_module.column_map_binding(loaded.build)
    return _stage_file(
        source,
        destination,
        expected=binding.sha256 if binding is not None else sha256_file(source),
        refusal=lambda: ColumnMapChecksumError(
            f"Release {loaded.store_id}: Column Map {source} changed while it was staged"
        ),
    )


def stage_regions_table(loaded: bundle_module.Bundle, destination: Path | str) -> Path:
    """Copy the bundle's recorded regions to `destination`, the path `plan()` passes as `--regions`.

    The bytes are read once and hashed after the copy, so a table changed or
    truncated while it is staged is refused by name rather than handed to the
    engine. A bundle that records none has nothing to stage (#459).
    """
    source = loaded.sparse_regions_path
    if source is None:
        raise ReferenceResourceError(
            f"Release {loaded.store_id} records no {bundle_module.SPARSE_REGIONS_SIDECAR} "
            "to stage"
        )
    if not source.is_file() or source.is_symlink():
        raise ReferenceResourceError(
            f"Release {loaded.store_id}: {source} is no longer a regular file inside the bundle"
        )
    return _stage_file(
        source,
        destination,
        expected=record_files.sha256(source),
        refusal=lambda: ReferenceResourceError(
            f"Release {loaded.store_id}: {source} changed while it was staged to {destination}"
        ),
    )


def stage_besd_file_sets(loaded: bundle_module.Bundle, destination: Path | str) -> Path:
    """Write the file sets `release.yaml` lists as the table `plan()` passes with `--file-sets` (#742)."""
    sets = besd_sources.file_sets(loaded.release.get("source_snapshot"))
    if sets is None:
        raise ReferenceResourceError(f"Release {loaded.store_id} lists no {besd_sources.FILE_SETS_KEY} to stage")
    return record_files.write_text(destination, besd_sources.table_text(sets))


def staged_besd_file_sets_is_current(loaded: bundle_module.Bundle, staged: Path | str) -> bool:
    """Whether `staged` is the table of the file sets the bundle lists, by content, as `staged_regions_is_current` asks."""
    sets, staged = besd_sources.file_sets(loaded.release.get("source_snapshot")), Path(staged)
    if sets is None or not staged.is_file() or staged.is_symlink():
        return False
    return staged.read_bytes() == besd_sources.table_text(sets).encode("utf-8")


def check_besd_file_sets_for_step(loaded: bundle_module.Bundle, root: Path | str, inputs: Iterable[Any]) -> None:
    """Have the step that reads the table of BESD file sets read what the bundle lists now (#742).

    The table is written again if it says anything else, which Snakemake cannot see, and every
    file must still be the one the bundle names. With a file set or an indel table that was
    replaced, or is another tissue's, the build would succeed. A step that does not read the
    table is left alone. 160 GB takes about 40 s.
    """
    staged = paths.besd_file_sets_path(loaded.store_id, root=root)
    if str(staged) not in {str(path) for path in inputs}:
        return
    if not staged_besd_file_sets_is_current(loaded, staged):
        stage_besd_file_sets(loaded, staged)
    named = [
        (entry["tissue"], path, entry[besd_sources.SHA256_KEY][name])
        for entry in besd_sources.file_sets(loaded.release.get("source_snapshot")) or ()
        for name, path in besd_sources.checksum_names(entry).items()
    ]
    with ThreadPoolExecutor(min(16, len(os.sched_getaffinity(0)))) as pool:
        found = list(pool.map(lambda item: sha256_file(item[1]) if item[1].is_file() else "missing", named))
    changed = [f"{path} ({tissue}): {actual}, not {wanted}" for (tissue, path, wanted), actual in zip(named, found) if actual != wanted]
    if changed:
        raise ReferenceResourceError(
            f"Release {loaded.store_id}: {len(changed)} BESD source file(s) are not the ones release.yaml names, by sha256: "
            + "; ".join(changed[:5])
        )


def _not_imputed_binding(loaded: bundle_module.Bundle) -> str:
    """The checksum the Build Recipe binds the carried not-imputed table to, or a refusal naming why (#618)."""
    disagreement = bundle_module.not_imputed_agreement(loaded)
    if disagreement:
        raise ReferenceResourceError(f"Release {loaded.store_id}: {disagreement}")
    if loaded.not_imputed_path is None:
        raise ReferenceResourceError(
            f"Release {loaded.store_id} carries no {bundle_module.NOT_IMPUTED_SIDECAR} to stage"
        )
    return bundle_module.not_imputed_binding(loaded.build)  # type: ignore[return-value]


def verify_not_imputed(loaded: bundle_module.Bundle) -> str:
    """The checksum the bundle's carried not-imputed table has and build.yaml binds, or a refusal naming it (#618).

    The workflow asks this when it plans a completion that reads the table, so
    a table edited, dropped or added after generation is refused before any job
    is scheduled, and the staging asks it again just before the step reads it.
    """
    expected = _not_imputed_binding(loaded)
    source = loaded.not_imputed_path
    if not source.is_file() or source.is_symlink() or sha256_file(source) != expected:
        raise ReferenceResourceError(
            f"Release {loaded.store_id}: {source} is not the table build.yaml binds "
            f"({bundle_module.NOT_IMPUTED_KEY}: sha256 {expected}); regenerate the bundle"
        )
    return expected


def stage_not_imputed(loaded: bundle_module.Bundle, destination: Path | str) -> Path:
    """Copy the bundle's bound not-imputed table to `destination`, the path `plan()` passes as `--not-imputed` (#618).

    Only the bytes `build.yaml` binds are staged: a table edited, dropped or
    added after generation is refused by name, and nothing is written.
    """
    expected = verify_not_imputed(loaded)
    source = loaded.not_imputed_path
    return _stage_file(
        source,
        destination,
        expected=expected,
        refusal=lambda: ReferenceResourceError(
            f"Release {loaded.store_id}: {source} changed while it was staged to {destination}"
        ),
    )


def stage_not_imputed_for_step(
    loaded: bundle_module.Bundle, artifact_root: Path | str, inputs: Iterable[Path | str]
) -> Path | None:
    """Stage the bound not-imputed table for a step that reads it, immediately before it runs (#618).

    A step whose inputs list `paths.not_imputed_path` -- a completion of a bundle
    that carries the table -- gets the bundle's bound bytes there afresh, so it
    never reads a copy left by an earlier attempt or changed since; a table that
    is not the one build.yaml binds is refused and nothing is staged. Any other
    step, and a bundle that declares no table, are left alone and `None` is
    returned.
    """
    staged = paths.not_imputed_path(loaded.store_id, root=artifact_root)
    # A recipe's own `complete.options.not-imputed` there is its input, never staged over.
    if not bundle_module.declares_not_imputed(loaded) or staged not in {Path(item) for item in inputs}:
        return None
    return stage_not_imputed(loaded, staged)


def staged_regions_is_current(loaded: bundle_module.Bundle, staged: Path | str) -> bool:
    """Whether `staged` holds exactly the bundle's recorded regions (#459).

    Snakemake decides by mtime, so a table edited to bytes older than the staged
    copy's would leave the build reading the stale copy -- in a forced run as in
    any other. The entry point asks this by content and restages what it answers
    False for (`release.stale_regions_outputs`), as it already does for the
    derived build manifest (#339). A bundle that records none has nothing to
    compare, and a missing or non-regular staged copy is Snakemake's to schedule.
    """
    source = loaded.sparse_regions_path
    staged_p = Path(staged)
    if source is None or not staged_p.is_file() or staged_p.is_symlink():
        return False
    try:
        return staged_p.read_bytes() == record_files.read_bytes(source)
    except OSError:
        return False


def verify_observed_view_check_for_releases(
    scheduled: Iterable[tuple[str, str]],
    *,
    registry_root: Path | str,
    executable: str | None = None,
) -> None:
    """Refuse a single-id completion on a runtime without `check-observed-view`.

    `scheduled` is the Snakemake dry run's `[(artifact_root, store_id)]`. A
    release that completes its own Store plans the Observed-View Check before
    its completion phase publishes (ADR 0037), so the runtime must provide it.
    A run with no such release returns immediately, so a two-id or
    Observed-Only release is never gated on this command (stores #306).
    """
    needing: list[str] = []
    for _root, store_id in scheduled:
        if bundle_module.load(store_id, registry_root=registry_root).completes_own_store:
            needing.append(store_id)
    if not needing:
        return

    resolved = executable if executable is not None else run.get_opengwasdb_executable()
    if not probe_opengwasdb_observed_view_capability(resolved):
        raise ObservedViewCheckRuntimeError(
            f"Release(s) {', '.join(sorted(needing))} complete their own Store, whose swap is "
            f"gated on the Observed-View Check: an opengwasdb runtime providing "
            f"`{OBSERVED_VIEW_CHECK_COMMAND}` (opengwas/opengwasdb#289). The resolved "
            f"opengwasdb is {resolved!r}. The engine pixi.lock resolves provides it: install "
            "the tracked lock with `pixi install` and re-run rather than substituting an "
            "executable on PATH."
        )


def verify_regions_for_releases(
    scheduled: Iterable[tuple[str, str]],
    *,
    registry_root: Path | str,
    executable: str | None = None,
) -> None:
    """Refuse a Ragged build of recorded regions on a runtime without `--regions`.

    `scheduled` is the Snakemake dry run's `[(artifact_root, store_id)]`. A
    release whose bundle records its regions (`sidecars/sparse_regions.tsv`) is
    built inside them, so the runtime's `build-ragged-ssf` must take `--regions`
    (opengwas/opengwasdb#430). A run in which no such release is scheduled
    returns immediately, so a Ragged build with no recorded regions, and every
    Dense or Hybrid release, is never gated on the flag (stores #459).
    """
    needing: list[str] = []
    for _root, store_id in scheduled:
        if needs_recorded_regions(bundle_module.load(store_id, registry_root=registry_root)):
            needing.append(store_id)
    if not needing:
        return

    resolved = executable if executable is not None else run.get_opengwasdb_executable()
    if not probe_opengwasdb_regions_capability(resolved):
        raise RegionsTableRuntimeError(
            f"Release(s) {', '.join(sorted(needing))} build a Ragged Store that records the regions "
            f"its bundle carries ({bundle_module.SPARSE_REGIONS_SIDECAR}), which needs an "
            f"opengwasdb runtime providing `{RAGGED_SSF_COMMAND} --{REGIONS_FLAG}` "
            f"(opengwas/opengwasdb#430). The resolved opengwasdb is {resolved!r}, whose "
            f"`{RAGGED_SSF_COMMAND} --help` does not list it. That capability is part of "
            "the next pinned runtime: install the lock carrying it with `pixi install` and "
            "re-run rather than substituting an executable on PATH. opengwas/opengwasdb#430 "
            "is what this run needs; nothing was written."
        )


def verify_besd_file_sets_for_releases(
    scheduled: Iterable[tuple[str, str]], *, registry_root: Path | str, executable: str | None = None
) -> None:
    """Refuse a build of several BESD file sets on a runtime without `--file-sets` (#742)."""
    needing = sorted(
        store_id for _root, store_id in scheduled
        if needs_besd_file_sets(bundle_module.load(store_id, registry_root=registry_root))
    )
    if not needing:
        return
    resolved = executable if executable is not None else run.get_opengwasdb_executable()
    if not _probe_flag(besd_sources.BESD_COMMAND, besd_sources.FILE_SETS_FLAG, resolved):
        raise BesdFileSetsRuntimeError(
            f"Release(s) {', '.join(needing)} build one Store from several BESD file sets, which needs "
            f"opengwasdb 0.60.0 or later (`{besd_sources.BESD_COMMAND} --{besd_sources.FILE_SETS_FLAG}`, "
            f"opengwas/opengwasdb#644). The resolved opengwasdb, {resolved!r}, does not list it; nothing was written."
        )


__all__ = [
    "BesdFileSetsRuntimeError",
    "check_besd_file_sets_for_step",
    "stage_besd_file_sets",
    "staged_besd_file_sets_is_current",
    "verify_besd_file_sets_for_releases",
    "ColumnMapChecksumError",
    "IndexedSubsetRuntimeError",
    "ObservedViewCheckRuntimeError",
    "ReferenceResourceError",
    "RegionsTableRuntimeError",
    "load_resource_declaration",
    "probe_opengwasdb_observed_view_capability",
    "probe_opengwasdb_regions_capability",
    "probe_opengwasdb_subset_capability",
    "sha256_file",
    "stage_column_map",
    "stage_regions_table",
    "stage_not_imputed",
    "stage_not_imputed_for_step",
    "staged_regions_is_current",
    "verify_column_map",
    "verify_column_maps_for_releases",
    "verify_indexed_subsets_for_releases",
    "verify_not_imputed",
    "verify_observed_view_check_for_releases",
    "verify_regions_for_releases",
    "verify_staged_column_map",
    "verify_variant_list_resource",
]
