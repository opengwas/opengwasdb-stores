"""The supported operator entry point for Phase A releases (#195).

    pixi run release OGS-00005 [OGS-00004 ...] [--config key=value ...]
    pixi run release OGS-00005 --config force=1     replace a published release
    pixi run release-dry OGS-00005                  plan only; writes nothing

It first refuses a named release whose Release Status the Release Bundle
contract does not let it build (`bundle.build_refusal`), before any lock is
taken. `all` means only the releases the contract lets through, and each one
left out is listed with the reason. An unbuilt parent the plan schedules is
refused the same way at preflight (#247).

It wraps one `snakemake --snakefile workflow/Snakefile` run with the guard no
Snakemake option can switch off:

1. Recovery. A publication a crash left half done (`publication.json`) is
   completed first, and a stray `store.opengwasdb.backup` is put back or
   archived, so no refusal below ever blocks recovery.
2. Preflight. A dry run lists the jobs. A published release that would be
   rebuilt is refused unless it is named with `--config force=1`, and a
   release holding a leftover records snapshot is refused until an operator
   resolves it. Nothing has been written when either refusal happens.
3. Snapshot. Each forced published release's `records/` is copied to
   `records.before-force-<UTC>/`.
4. The run, with `--config release_run=<UTC>` naming this run, and so any
   snapshot it took. Under that token a register job publishes but leaves
   `publication.json` in place.
5. Settlement. Each publication the run left is completed if it needs to be,
   Snakemake's mark that a killed register job's output is incomplete is
   cleared, and only then is the marker removed. A crash at any point before
   that leaves the marker, so the next run's recovery repeats the step. Then a
   failed run's snapshots are restored and a successful run's are archived.

A named, unforced release whose Store is published and whose recipe now
declares post steps (`top-hits`, `rho`, `clump`) its records lack is not
handed to Snakemake: they are added to the published Store in place, on a
reflink copy, then validated, published and registered, with no rebuild and
no `force` (`ogstores.post_additions`, ADR 0044). Every unforced release a
run touches, `all`'s too, is refused when the mode finds its records no longer
describe the Store its bundle plans; a release the mode published with nothing
missing is left to Snakemake, which settles the edges between its post steps.

`--resolve-snapshot restore|delete` carries out an operator's resolution of
a leftover snapshot, and clears Snakemake's incomplete marks for that release.

Two runs never touch one release at once. Each run holds an exclusive
`fcntl.flock` on `<artifact-root>/.release-locks/<ID>.lock` for every release
it touches, from recovery through settlement, and passes it to Snakemake's
supervisor. A second run of a locked release is refused as "in progress"; the
kernel drops the lock when the holders die, which is what tells a live run
from a dead one's leftovers. Ctrl-C or SIGTERM stops Snakemake (one SIGINT to
its process group), waits for it, and settles the run as failed.

The options are an allowlist. Anything else, including `--no-hooks` and
`--touch`, is refused before anything is written. Running `snakemake`
directly bypasses this entry point, and with it everything above except the
Snakefile's own `onstart` refusal.
"""

from __future__ import annotations

import dataclasses
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

from ogstores import (
    amendment,
    besd_sources,
    bundle,
    manifest,
    paths,
    post_additions,
    register,
    release_identity,
    resources,
    run,
    runtime,
    staged_publication,
)
from ogstores.plan import BUILD_PHASE, REGISTER_STEPS
from ogstores.plan import plan as plan_steps

SNAKEFILE: Path = paths.REPO_ROOT / "workflow" / "Snakefile"

# Test-only: the directory Snakemake runs in, and so keeps its `.snakemake/`
# locks and metadata in, instead of the repository root. Every Snakemake run
# deletes that whole lock directory when it exits, and `--unlock` clears every
# lock in it, so test processes running side by side each need their own.
SNAKEMAKE_DIRECTORY_ENV: str = "OGSTORES_TEST_SNAKEMAKE_DIRECTORY"

# Configuration only the entry point may set.
RESERVED_CONFIG_KEYS: frozenset[str] = frozenset({"release_run"})

# The entry point's own crash boundaries, in run order (#195). The register
# job's are register.PUBLICATION_BOUNDARIES; "marker-removed" is in both,
# because a direct register_release() removes its own marker.
ENTRY_POINT_BOUNDARIES: tuple[str, ...] = (
    "snapshots-taken",
    "before-settle",
    "metadata-cleaned",
    "marker-removed",
)

# Options that would bypass or weaken the guard. They are named in the refusal;
# every other option outside the allowlist is refused too.
UNSAFE_OPTIONS: frozenset[str] = frozenset({
    "--no-hooks",
    "--touch", "-t",
    "--forceall", "-F",
    "--forcerun", "-R",
    "--force", "-f",
    "--nolock",
    "--ignore-incomplete", "--ii",
    "--keep-incomplete",
    "--delete-all-output",
    "--delete-temp-output",
    "--unlock",
    "--cleanup-metadata", "--cm",
    "--snakefile", "-s",
    "--directory", "-d",
    "--force-use-threads",
})
ALLOWED_OPTIONS: str = (
    "release ids or `all`, --config key=value ..., --cores N, --dry-run, "
    "--keep-going, --recover-publication, --rerun-incomplete, --resolve-snapshot restore|delete, --stage"
)
SNAPSHOT_RESOLUTIONS: frozenset[str] = frozenset({"restore", "delete"})

_TARGET = re.compile(r"\AOGS-\d{5}\Z|\Aall\Z")
_WILDCARDS = re.compile(r"^\s*wildcards:\s*(?P<body>.*)$")
_RELEASE_JOB = re.compile(
    r"^\s*(?:local)?rule (?P<rule>step|register|completion_register|build_manifest|column_map|sparse_regions|besd_file_sets):\s*$"
)


class UsageError(ValueError):
    """An invocation the entry point refuses before writing anything."""


@dataclass
class Invocation:
    targets: list[str] = field(default_factory=list)
    config: dict[str, str] = field(default_factory=dict)
    cores: str = "all"
    dry_run: bool = False
    keep_going: bool = False
    rerun_incomplete: bool = False
    resolve_snapshot: str | None = None
    recover_publication: bool = False
    stage: bool = False
    staged_store_ids: frozenset[str] | None = None


def parse_invocation(argv: Iterable[str]) -> Invocation:
    """Parse the operator's words, refusing any option outside the allowlist."""
    words = list(argv)
    inv = Invocation()
    i = 0
    while i < len(words):
        word = words[i]
        if word in ("-n", "--dry-run", "--dryrun"):
            inv.dry_run = True
        elif word == "--stage":
            inv.stage = True
        elif word in ("-k", "--keep-going"):
            inv.keep_going = True
        elif word == "--recover-publication":
            inv.recover_publication = True
        elif word in ("--rerun-incomplete", "--ri"):
            inv.rerun_incomplete = True
        elif word in ("-c", "--cores"):
            if i + 1 >= len(words):
                raise UsageError(f"{word} needs a value")
            i += 1
            inv.cores = _cores(words[i])
        elif word.startswith("--cores="):
            inv.cores = _cores(word.split("=", 1)[1])
        elif word == "--resolve-snapshot" or word.startswith("--resolve-snapshot="):
            if "=" in word:
                action = word.split("=", 1)[1]
            elif i + 1 < len(words):
                i += 1
                action = words[i]
            else:
                raise UsageError("--resolve-snapshot needs `restore` or `delete`")
            if action not in SNAPSHOT_RESOLUTIONS:
                raise UsageError(f"--resolve-snapshot takes `restore` or `delete`, not {action!r}")
            inv.resolve_snapshot = action
        elif word == "--config" or word.startswith("--config="):
            items = [word.split("=", 1)[1]] if word.startswith("--config=") else []
            while i + 1 < len(words) and "=" in words[i + 1] and not words[i + 1].startswith("-"):
                i += 1
                items.append(words[i])
            if not items:
                raise UsageError("--config needs key=value entries")
            for item in items:
                key, _, value = item.partition("=")
                if not key:
                    raise UsageError(f"--config entry {item!r} has no key")
                if key in RESERVED_CONFIG_KEYS:
                    raise UsageError(f"--config {key} is set by the entry point, not by an operator")
                if key in inv.config:
                    raise UsageError(f"--config {key} is given twice")
                inv.config[key] = value
        elif word.split("=", 1)[0] in UNSAFE_OPTIONS:
            raise UsageError(
                f"{word} is refused: it would bypass or weaken the release guard (#195). "
                f"Accepted: {ALLOWED_OPTIONS}"
            )
        elif word.startswith("-"):
            raise UsageError(f"{word} is not accepted. Accepted: {ALLOWED_OPTIONS}")
        elif _TARGET.match(word):
            inv.targets.append(word)
        else:
            raise UsageError(f"{word!r} is not a release id (OGS-NNNNN) or `all`")
        i += 1
    if inv.resolve_snapshot is not None and (len(inv.targets) != 1 or inv.targets[0] == "all" or inv.dry_run):
        raise UsageError("--resolve-snapshot needs exactly one release id, and no --dry-run")
    if inv.recover_publication and (
        len(inv.targets) != 1 or inv.targets[0] == "all" or inv.dry_run or inv.resolve_snapshot is not None
    ):
        raise UsageError(
            "--recover-publication needs exactly one release id, and no --dry-run or --resolve-snapshot"
        )
    return inv


def _cores(value: str) -> str:
    if value != "all" and not value.isdigit():
        raise UsageError(f"--cores takes a number or `all`, not {value!r}")
    return value


def snakemake_directory(inv: Invocation | None = None) -> Path:
    """Keep staged workflow metadata in the staged checkout."""
    if inv is not None and inv.stage:
        return Path(inv.config["registry_root"]).parent
    return Path(os.environ.get(SNAKEMAKE_DIRECTORY_ENV) or paths.REPO_ROOT)


def staged_history_options(inv: Invocation | None) -> list[str]:
    """The options that keep a staged Snakemake's history in the staged checkout, whatever profile it inherits (#618).

    Snakemake reads a profile's settings as defaults that its own command line
    overrides, so a profile selected by `SNAKEMAKE_PROFILE` or a workflow
    profile cannot move a staged run's working directory, or its database
    backend's URL, away from the checkout `_stage_destinations` guards. The
    URL given is the one the database backend would choose there by itself,
    and the file backend does not read it, so the backend a profile selects is
    kept. A run that is not staged is given nothing.
    """
    if inv is None or not inv.stage:
        return []
    directory = snakemake_directory(inv)
    return [
        "--directory", str(directory),
        "--persistence-backend-db-url", f"sqlite:///{directory / '.snakemake' / 'metadata.db'}",
    ]


def _first_step_manifest_and_record(loaded: bundle.Bundle, root: Path) -> tuple[Path | None, Path]:
    """The build manifest a bundle's first planned step reads (None if it reads none), and its record."""
    first = plan_steps(loaded, artifact_root=root)[0]
    manifest_p = paths.build_manifest_path(loaded.store_id, root=root)
    return (
        manifest_p if manifest_p in first.inputs else None,
        paths.record_path(loaded.store_id, first.name, root=root),
    )


def _build_manifest_read_by_first_step(
    store_id: str, registry_root: Path, root: Path
) -> tuple[bundle.Bundle, Path | None, Path]:
    """The bundle, the build manifest its first planned step reads (None if it reads none), and that step's record."""
    b = bundle.load(store_id, registry_root=registry_root)
    return (b, *_first_step_manifest_and_record(b, root))


def _named_releases_and_parents(
    store_ids: Iterable[str], registry_root: Path
) -> list[tuple[str, bundle.Bundle]]:
    """Each named registered release and every registered parent it derives from, once each.

    A run's build work is not only what it names: a named child schedules its
    parent's build too, so anything compared against what a build would read has
    to cover the parents (#339, #459).
    """
    registered = set(registered_ids(registry_root))
    seen: set[str] = set()
    pending = [store_id for store_id in store_ids if store_id in registered]
    found: list[tuple[str, bundle.Bundle]] = []
    while pending:
        store_id = pending.pop()
        if store_id in seen:
            continue
        seen.add(store_id)
        loaded = bundle.load(store_id, registry_root=registry_root)
        if loaded.derived_from in registered:
            pending.append(loaded.derived_from)
        found.append((store_id, loaded))
    return found


def forced_run_outputs(forced: Iterable[str], registry_root: Path, root: Path) -> list[str]:
    """The files whose jobs a forced release reruns, so it rebuilds whatever its mtimes and content say (#339).

    Snakemake's `--forcerun <file>` reruns the job that writes the file and
    every job downstream of it. For each forced release that is its build
    manifest, when its first step reads one, and its first planned step's
    record: the whole build phase, and through its `register` record the
    completion phase of a release that completes its own Store. Only the
    forced releases are named, so no other release in the run is touched. An
    id that is not registered is left to the Snakefile, which names the
    registered ones.
    """
    registered = set(registered_ids(registry_root))
    outputs: list[str] = []
    for store_id in sorted(set(forced) & registered):
        _, manifest_p, first_record = _build_manifest_read_by_first_step(store_id, registry_root, root)
        if manifest_p is not None:
            outputs.append(str(manifest_p))
        outputs.append(str(first_record))
    return outputs


def stale_manifest_outputs(store_ids: Iterable[str], registry_root: Path, root: Path) -> list[str]:
    """The build manifests whose `work/` copies the bundle would no longer produce (#339).

    Snakemake decides by mtime, so a changed `analyses.tsv` with an older mtime,
    or a sidecar it cannot read, would schedule nothing. Each named release,
    and every registered parent it derives from, whose manifest and sidecar
    exist but are not `manifest.build_manifest_is_current` has its manifest
    named here, to be rerun with everything downstream. Nothing is written.
    """
    outputs: list[str] = []
    for store_id, loaded in _named_releases_and_parents(store_ids, registry_root):
        manifest_p, _ = _first_step_manifest_and_record(loaded, root)
        sidecar_p = paths.build_manifest_sidecar_path(store_id, root=root)
        if (
            manifest_p is not None
            and manifest_p.is_file()
            and sidecar_p.is_file()
            and not manifest.build_manifest_is_current(loaded.analyses_path, manifest_p, sidecar_p)
        ):
            outputs.append(str(manifest_p))
    return sorted(outputs)


def stale_regions_outputs(store_ids: Iterable[str], registry_root: Path, root: Path) -> list[str]:
    """The staged regions tables whose bytes no longer match the bundle's (#459).

    Snakemake decides by mtime, so a bundle's `sidecars/sparse_regions.tsv`
    edited to bytes older than the staged copy -- or a staged copy left by an
    earlier run from a table since changed -- would leave the build reading the
    stale copy. That is true of a forced run too, whose `--forcerun` names the
    release's records and its derived manifest, not this file. Every release the
    run will build -- each named one and every registered parent it derives from,
    as `stale_manifest_outputs` covers them -- whose staged copy exists but is not
    `resources.staged_regions_is_current` has it named here, to be restaged with
    everything downstream of it. A missing copy, and a table rewritten with the
    same bytes, are left to Snakemake. Nothing is written.
    """
    outputs: list[str] = []
    for store_id, loaded in _named_releases_and_parents(store_ids, registry_root):
        if loaded.sparse_regions_path is None:
            continue
        staged = paths.regions_table_path(store_id, root=root)
        if staged.is_file() and not resources.staged_regions_is_current(loaded, staged):
            outputs.append(str(staged))
    return sorted(outputs)


def stale_besd_file_sets_outputs(store_ids: Iterable[str], registry_root: Path, root: Path) -> list[str]:
    """The staged tables of BESD file sets that no longer say what `release.yaml` lists (#742).

    The staging rule has no input: `release.yaml` is rewritten whenever a release's
    status changes, which must not rebuild the Store. So a changed list is found here.
    """
    outputs: list[str] = []
    for store_id, loaded in _named_releases_and_parents(store_ids, registry_root):
        staged = paths.besd_file_sets_path(store_id, root=root)
        if (
            besd_sources.file_sets(loaded.release.get("source_snapshot")) is not None
            and staged.is_file() and not resources.staged_besd_file_sets_is_current(loaded, staged)
        ):
            outputs.append(str(staged))
    return sorted(outputs)


def force_run_files(
    inv: Invocation, force: bool, requested: Iterable[str], registry_root: Path, root: Path
) -> list[str]:
    """Everything the entry point reruns whatever Snakemake's mtimes say: forced releases and stale staged inputs."""
    files = forced_run_outputs(run.forced_releases(force, inv.targets), registry_root, root)
    files += stale_manifest_outputs(requested, registry_root, root)
    files += stale_regions_outputs(requested, registry_root, root)
    files += stale_besd_file_sets_outputs(requested, registry_root, root)
    return list(dict.fromkeys(files))


def snakemake_argv(
    inv: Invocation,
    *,
    dry_run: bool,
    extra_config: dict[str, str] | None = None,
    force_run: Iterable[str] = (),
) -> list[str]:
    """The one Snakemake command line, with the ids before `--config`, which takes every word after it.

    `force_run` is the entry point's own `--forcerun`, from `forced_run_outputs`;
    an operator cannot pass one (`UNSAFE_OPTIONS`). It follows the targets, since
    it takes every word up to the next option.
    """
    argv = [sys.executable, "-m", "snakemake", "--snakefile", str(SNAKEFILE), "--cores", inv.cores,
            *staged_history_options(inv)]
    if dry_run:
        argv.append("--dry-run")
    if inv.keep_going:
        argv.append("--keep-going")
    if inv.rerun_incomplete:
        argv.append("--rerun-incomplete")
    argv.extend(inv.targets)
    force_run = list(force_run)
    if force_run:
        argv.extend(["--forcerun", *force_run])
    config = {**inv.config, **(extra_config or {})}
    if config:
        argv.append("--config")
        argv.extend(f"{key}={value}" for key, value in config.items())
    return argv


def _scheduled(dry_run_output: str) -> list[tuple[str, str, str, str | None]]:
    """The (rule, artifact root, store_id, step) of every release job a Snakemake dry run scheduled.

    Every step, register, completion_register, build_manifest, column_map,
    sparse_regions and besd_file_sets job prints its wildcards after its rule line, so a job block
    without them means the output is not what this parser expects, and that
    fails loudly rather than under-reporting what the run will touch. `step` is
    `None` for a job with no `step` wildcard (`build_manifest`, `column_map`,
    `sparse_regions`, `besd_file_sets`, `register`, `completion_register`). A rule the Snakefile
    can schedule and this pattern does not know is the failure this guard
    exists for (#459).
    """
    found: list[tuple[str, str, str, str | None]] = []
    jobs = 0
    rule: str | None = None
    for line in dry_run_output.splitlines():
        job = _RELEASE_JOB.match(line)
        if job:
            jobs += 1
            rule = job["rule"]
        match = _WILDCARDS.match(line)
        if not match:
            continue
        fields = dict(part.split("=", 1) for part in match["body"].split(", ") if "=" in part)
        if "root" in fields and "store_id" in fields:
            found.append((rule or "", fields["root"], fields["store_id"], fields.get("step")))
            rule = None
    if len(found) != jobs:
        raise RuntimeError(
            f"The dry run listed {jobs} release job(s) but the wildcards of {len(found)}; "
            "refusing to guess what the run would touch"
        )
    return found


def scheduled_jobs(dry_run_output: str) -> list[tuple[str, str, str | None]]:
    """The (artifact root, store_id, step) of every job a Snakemake dry run scheduled.

    The runtime guard needs the step to tell a real parent rebuild from an
    enhancement-only job on the same Store (#218).
    """
    jobs = {(root, store_id, step) for _rule, root, store_id, step in _scheduled(dry_run_output)}
    return sorted(jobs, key=lambda job: (job[0], job[1], job[2] or ""))


def scheduled_records(dry_run_output: str) -> list[tuple[str, str, str | None]]:
    """The (artifact root, store_id, record) of every job a Snakemake dry run scheduled.

    `record` is the record the job writes (`run.job_record`), None for
    `build_manifest`, `column_map`, `sparse_regions` and `besd_file_sets`, so the preflight can
    tell a completion-phase job from a build-phase one (#305).
    """
    records = {
        (root, store_id, run.job_record(rule, step)) for rule, root, store_id, step in _scheduled(dry_run_output)
    }
    return sorted(records, key=lambda job: (job[0], job[1], job[2] or ""))


def scheduled_releases(dry_run_output: str) -> list[tuple[str, str]]:
    """The (artifact root, store_id) of every job a Snakemake dry run scheduled."""
    return sorted({(root, store_id) for root, store_id, _step in scheduled_jobs(dry_run_output)})


def registered_ids(registry_root: Path, *, selected: frozenset[str] | None = None) -> list[str]:
    if not registry_root.is_dir():
        return []
    return sorted(
        d.name for d in registry_root.iterdir()
        if (selected is None or d.name in selected)
        and d.is_dir() and paths.is_valid_store_id(d.name) and (d / "release.yaml").is_file()
    )


def _bundles(registry_root: Path, store_ids: Iterable[str]) -> list[bundle.Bundle]:
    return [bundle.load(store_id, registry_root=registry_root) for store_id in sorted(set(store_ids))]


def resolve_targets(inv: Invocation, registry_root: Path) -> tuple[list[str], list[str]]:
    """Resolve an invocation's targets to release ids, refusing any it may not build (#247).

    A named, registered release the contract does not let through is refused
    with `bundle.NotBuildableError`. An unregistered id is left to the
    Snakefile, which names the registered ones. `all` (or no target) means
    every registered release the contract lets through. Returns those ids and
    the refusal of each release `all` left out, so the operator sees it.
    """
    named = [t for t in inv.targets if t != "all"]
    registered = registered_ids(registry_root)
    bundle.refuse_unbuildable(_bundles(registry_root, (t for t in named if t in registered)))
    if named and "all" not in inv.targets:
        return named, []
    buildable, left_out = bundle.partition_buildable(_bundles(registry_root, registered))
    return [b.store_id for b in buildable], left_out


def _cleanup_metadata(inv: Invocation, files: Iterable[Path], *, root: Path) -> None:
    """Clear Snakemake's metadata, and its marks that a killed job left them incomplete, for these outputs.

    Snakemake's own `--cleanup-metadata` is the supported way to do it, in one
    call for all of them: it clears each file it can, then exits 1 naming the
    ones whose metadata "was not present", such as a killed job that never
    wrote any. That one outcome is expected; any other failure is raised.
    """
    files = [str(path) for path in files]
    if not files:
        return
    argv = [sys.executable, "-m", "snakemake", "--snakefile", str(SNAKEFILE), *staged_history_options(inv),
            "--cleanup-metadata", *files]
    if inv.config:
        argv += ["--config", *(f"{key}={value}" for key, value in inv.config.items())]
    result = subprocess.run(argv, cwd=snakemake_directory(inv), env=snakemake_env(root), capture_output=True, text=True)
    output = result.stdout + result.stderr
    if result.returncode != 0 and "because the metadata was not present" not in output:
        raise RuntimeError(f"Could not clear Snakemake's metadata for {', '.join(files)}:\n{output}")


def resolve_snapshot(inv: Invocation, store_id: str, root: Path, action: str) -> str:
    """Carry out an operator's resolution of a leftover records snapshot (#195).

    A forced run killed before it began to publish leaves the release's Store
    and Validation Record untouched, its records snapshot, and possibly records
    the run rewrote. Which records describe the Store is the operator's call
    (decided 7 Oct 2026). `restore` puts the snapshot back as `records/`;
    `delete` keeps `records/` as it is. Either way Snakemake's marks that the
    killed run's outputs are incomplete are then cleared, so the next run is
    not stopped by `IncompleteFilesException`.
    """
    if paths.publication_marker(store_id, root=root).exists():
        raise run.PublicationPendingError(
            f"{store_id} has a pending publication, not a leftover snapshot; "
            f"`pixi run release {store_id}` completes it"
        )
    snapshots = run.pending_force_snapshots(store_id, root)
    if len(snapshots) != 1:
        raise UsageError(f"{store_id} has {len(snapshots)} records snapshot(s), not one: {snapshots}")
    snapshot = snapshots[0]
    if action == "restore":
        run.restore_force_snapshot(snapshot)
    else:
        shutil.rmtree(snapshot)
    _cleanup_metadata(inv, release_outputs(store_id, root), root=root)
    return (
        f"release: {'restored' if action == 'restore' else 'deleted'} {snapshot} and cleared "
        f"Snakemake's incomplete marks for {store_id}. If Snakemake now reports the working "
        "directory locked, check that no other run is active, then run "
        "`snakemake --snakefile workflow/Snakefile --unlock`."
    )


def publication_outputs(marker: dict, store_id: str, root: Path) -> list[Path]:
    """The records whose Snakemake metadata a publication's finish clears.

    The register record it writes, whose incomplete mark a killed register job
    leaves (#195). For an addition of post steps in place, every record its
    register lists too (ADR 0044): a step now follows an added one, so its
    recorded inputs changed, and Snakemake's `input` trigger would reschedule
    it. For a release completed again too, whose recipe may name other references,
    with its build phase's when that was run again from source.
    """
    register_step = register.publication_register_step(marker)
    outputs = [paths.record_path(store_id, register_step, root=root)]
    record = marker.get("register_record") or {}
    if post_additions.BLOCK in record or amendment.RECOMPLETION_BLOCK in record:
        outputs += [Path(str(p)) for p in record.get("inputs") or []]
    if (record.get(amendment.RECOMPLETION_BLOCK) or {}).get(amendment.REBUILT_FROM_SOURCE):
        # Its build phase's records are new too, registered before the marker was written.
        build_p = paths.record_path(store_id, REGISTER_STEPS[BUILD_PHASE], root=root)
        outputs += [build_p, *(Path(str(p)) for p in (run.read_record(build_p) or {}).get("inputs") or [])]
    return outputs


def finish_publication(inv: Invocation, store_id: str, root: Path | str, *, by: str = register.BY_ROUTE) -> bool:
    """Finish a release's pending publication, removing its marker last (#195).

    `complete_publication` brings the Store and archive into line and rewrites
    the two records the marker holds (identical, after a register job that ran
    to the end). Then Snakemake's metadata for the records the publication
    names is cleared (`publication_outputs`), and only then is
    `publication.json` removed. A crash anywhere in here leaves the marker, so
    the next run repeats this function, cleanup included. Returns whether a
    publication was pending. `by` is `complete_publication`'s admission: on
    the way, a corrected rebuild's is refused (#627).
    """
    marker = register.complete_publication(
        store_id, root, finalize=False,
        staged_registry=Path(inv.config["registry_root"]) if inv.stage else None, by=by,
    )
    if marker is None:
        return False
    if (marker["register_record"].get(amendment.RECOMPLETION_BLOCK) or {}).get(amendment.REBUILT_FROM_SOURCE):
        settle_rebuilt_files(store_id, Path(root), Path(marker["archive"]), register.published_release_id(marker))
    _cleanup_metadata(inv, publication_outputs(marker, store_id, Path(root)), root=Path(root))
    run.fault_boundary("metadata-cleaned")
    register.remove_publication_marker(store_id, root)
    return True


def settle_rebuilt_files(store_id: str, root: Path, archive: Path, release_id: str) -> None:
    """Move a build from source's manifest and Admission record beside the Store it published (ADR 0037).

    The old Admission record goes to the archive. Each is moved only while it is still in the
    private root, so a killed publication's next run moves what is left. The private root may
    hold another rebuild instead, while a later addition or correction of the release this
    route published last is finished: it is left alone.
    """
    from ogstores import recomplete  # which imports this module as it runs

    private = paths.recompletion_root(store_id, root=root)
    if (run.read_record(private / recomplete.STATE) or {}).get("release_id") != release_id:
        return
    fresh = paths.admission_record_path(store_id, root=private)
    if fresh.exists():
        live = paths.admission_record_path(store_id, root=root)
        if live.exists():
            live.rename(archive / live.name)
        fresh.rename(live)
    for of in (paths.build_manifest_path, paths.build_manifest_sidecar_path):
        if of(store_id, root=private).exists():
            of(store_id, root=private).replace(of(store_id, root=root))


def correction_pending(store_id: str, root: Path | str) -> bool:
    """Whether the Store's pending publication is an interrupted corrected rebuild's (#627).

    ADR 0045's amendment of 17 Dec 2026 makes its recovery manual and
    confined to that Store: only `recover_publication` finishes it.
    """
    return release_identity.interrupted_correction(register.load_publication_marker(store_id, root))


def _awaiting_operator(store_id: str) -> str:
    return f"release: {register.awaiting_operator(store_id)}."


def recover_publication(inv: Invocation, store_id: str, root: Path | str) -> str:
    """Finish one Store's pending publication on its operator's word (#627).

    The publication is verified as every recovery is (`finish_publication`):
    a staged Store that is not the one the marker bound is refused and the
    marker kept. No other Store is touched, and nothing is rolled back.
    """
    if not finish_publication(inv, store_id, root, by=register.BY_OPERATOR):
        raise run.PublicationPendingError(f"{store_id} has no pending publication to recover")
    return f"release: completed the interrupted publication of {store_id}"


class ReleaseInProgressError(RuntimeError):
    """Another live run holds the release's lock."""


def _holder(fd: int) -> str:
    try:
        text = os.pread(fd, 4096, 0).decode("utf-8", errors="replace").strip()
    except OSError:
        text = ""
    return text or "pid unknown"


class ReleaseLocks:
    """The exclusive per-release locks one entry-point run holds (#195).

    Per release, not per artifact root: a release build can run for hours, and
    one lock per root would stop every other release meanwhile. Locks are only
    ever tried, never waited for, so two runs cannot deadlock. Each lock file
    holds its holder's pid for the refusal message.
    """

    def __init__(self, root: Path | str, *, staged: bool = False) -> None:
        self.root = Path(root)
        self.staged = staged
        self._fds: dict[str, int] = {}

    def holds(self, store_id: str) -> bool:
        return store_id in self._fds

    def acquire(self, store_id: str) -> None:
        if store_id in self._fds:
            return
        lock_p = paths.release_lock_path(store_id, root=self.root)
        lock_p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_p, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReleaseInProgressError(
                    f"a run of {store_id} is in progress ({_holder(fd)}). Nothing was written; "
                    "wait for it to finish."
                ) from None
            if self.staged:
                paths.require_unshared_stage_file(lock_p, os.fstat(fd))
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"pid {os.getpid()}, started {run.utc_stamp()}\n".encode(), 0)
        except BaseException:
            os.close(fd)
            raise
        self._fds[store_id] = fd

    def try_acquire(self, store_id: str) -> bool:
        try:
            self.acquire(store_id)
        except ReleaseInProgressError:
            return False
        return True

    def release(self, store_id: str) -> None:
        fd = self._fds.pop(store_id, None)
        if fd is not None:
            os.close(fd)

    def release_all(self) -> None:
        for store_id in list(self._fds):
            self.release(store_id)

    def fds(self) -> tuple[int, ...]:
        return tuple(self._fds.values())


class _StagedReleaseLocks(ReleaseLocks):
    """Keep normal staged writes out of the Increment's shared partial Store path."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, staged=True)
        self._increments = ReleaseLocks(paths.increment_locks_root(root), staged=True)

    def acquire(self, store_id: str) -> None:
        if self.holds(store_id):
            return
        lock_path = paths.release_lock_path(store_id, self._increments.root)
        paths.require_no_serving_aliases((lock_path,))
        paths.require_unlinked_stage_path(lock_path, self.root)
        paths.require_stage_write_path(lock_path, self.root)
        try:
            self._increments.acquire(store_id)
        except ReleaseInProgressError as exc:
            raise ReleaseInProgressError(f"cannot take the private Increment lock for {store_id}: {exc}") from None
        try:
            super().acquire(store_id)
        except BaseException:
            self._increments.release(store_id)
            raise

    def release(self, store_id: str) -> None:
        try:
            super().release(store_id)
        finally:
            self._increments.release(store_id)

    def fds(self) -> tuple[int, ...]:
        # Snakemake must continue to hold both leases if its entry point dies.
        return super().fds() + self._increments.fds()


@contextmanager
def held_for_registration(store_id: str, root: Path | str, release_run: str | None) -> Iterator[None]:
    """A Snakemake register job's hold on its release's lock while it publishes (#627).

    Publishing moves the Store a pinned read may hold (`held_shared`), so the
    job holds the release's lock exclusively. Under the entry point
    (`release_run`), the entry point already holds it for the whole run and
    its Snakemake inherits it; the job taking it again would refuse itself.
    There the lock must be held, by that run: one that is not refuses, and
    nothing is registered. Run directly, the job takes the lock for itself,
    tried and never waited for, so a reader or a run holding it refuses the
    job, and lets it go when the job ends. Only this release's lock is taken.
    """
    if release_run:
        if lock_holder(store_id, root) is None:
            raise register.RegisterError(
                f"Cannot register {store_id}: the job names the entry-point run {release_run}, but that run "
                f"holds no lock on {store_id} ({paths.release_lock_path(store_id, root=root)}). Nothing was registered."
            )
        yield
        return
    locks = ReleaseLocks(root)
    locks.acquire(store_id)
    try:
        yield
    finally:
        locks.release(store_id)


@contextmanager
def held_shared(store_id: str, root: Path | str) -> Iterator[None]:
    """Hold a release's lock shared, for a reader, until the block ends (#627).

    Every run, publication, Increment, rewrite and recovery of the release
    takes this lock exclusively (`ReleaseLocks`), so none of them can start
    while it is held, and readers share it. It is tried, never waited for,
    like every release lock: one held exclusively raises
    `ReleaseInProgressError`, naming its holder. Only this release's lock is
    taken, so no lock order is involved. The file is created if it is missing,
    as a run creates it, and never written.
    """
    lock_p = paths.release_lock_path(store_id, root=root)
    lock_p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_p, os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseInProgressError(f"a run of {store_id} holds its lock ({_holder(fd)})") from None
        yield
    finally:
        os.close(fd)


def lock_holder(store_id: str, root: Path | str) -> str | None:
    """Who holds a release's lock, or None; it reads, never creates or writes."""
    lock_p = paths.release_lock_path(store_id, root=root)
    if not lock_p.is_file():
        return None
    fd = os.open(lock_p, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return _holder(fd)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def held_by_live_runs(
    registry_root: Path, root: Path | str, *, selected: frozenset[str] | None = None,
) -> frozenset[str]:
    """The registered releases whose lock a live run holds; it reads, never writes."""
    return frozenset(
        store_id for store_id in registered_ids(registry_root, selected=selected)
        if lock_holder(store_id, root) is not None
    )


def release_outputs(store_id: str, root: Path | str) -> list[Path]:
    """The outputs Snakemake may mark incomplete for a release: its records, derived inputs and staged table."""
    records = paths.records_dir(store_id, root=root)
    outputs = sorted(records.glob("*.json")) if records.is_dir() else []
    staged_maps = paths.column_map_path(store_id, "*", root=root)
    return outputs + [
        paths.build_manifest_path(store_id, root=root),
        paths.build_manifest_sidecar_path(store_id, root=root),
        *sorted(staged_maps.parent.glob(staged_maps.name)),
        paths.regions_table_path(store_id, root=root),
        paths.besd_file_sets_path(store_id, root=root),
    ]


def recover_releases(inv: Invocation, registry_root: Path, root: Path, locks: ReleaseLocks) -> list[str]:
    """Finish what a crash interrupted, before any refusal runs (#195).

    Only a release whose lock this run holds, or can take, is recovered: a
    locked one belongs to a live run, whose marker or backup is its own
    business. A lock taken only for recovery is released at once.
    """
    messages: list[str] = []
    for store_id in registered_ids(registry_root, selected=inv.staged_store_ids):
        held_before = locks.holds(store_id)
        if not held_before and not locks.try_acquire(store_id):
            continue
        try:
            if correction_pending(store_id, root):
                messages.append(_awaiting_operator(store_id))
            elif finish_publication(inv, store_id, root):
                messages.append(f"release: completed the interrupted publication of {store_id}")
            elif paths.backup_store_path(store_id, root=root).is_dir():
                run._recover_pending_backup(store_id, root)
                messages.append(f"release: recovered {paths.backup_store_path(store_id, root=root)}")
        finally:
            if not held_before:
                locks.release(store_id)
    return messages


def settle(inv: Invocation, scheduled: list[tuple[str, str]], snapshots: list[Path], succeeded: bool) -> None:
    """Finish every publication the run left, then resolve its snapshots.

    A failed run's restored records get Snakemake's incomplete marks cleared,
    as `--resolve-snapshot` does, so the next run is not stopped by them. A
    failed run's interrupted correction is left, marker and snapshot, for its
    operator (`recover_publication`).
    """
    held: set[tuple[str, str]] = set()
    for root, store_id in scheduled:
        if not succeeded and correction_pending(store_id, root):
            held.add((str(Path(root)), store_id))
            print(_awaiting_operator(store_id), file=sys.stderr)
        # The preflight refused every scheduled release's pending marker, so what is left is this run's.
        elif finish_publication(inv, store_id, root, by=register.BY_OWN_RUN if succeeded else register.BY_ROUTE):
            print(f"release: finished the publication of {store_id}")
    snapshots = [s for s in snapshots if (str(s.parent.parent), s.parent.name) not in held]
    restored = [s for s in snapshots if s.exists()] if not succeeded else []
    run.settle_force_snapshots(snapshots, succeeded=succeeded)
    for snapshot in restored:
        store_id, root = snapshot.parent.name, snapshot.parent.parent
        _cleanup_metadata(inv, release_outputs(store_id, root), root=root)
        print(f"release: restored the records of {store_id} from {snapshot.name}")


class _Interrupted(Exception):
    """SIGTERM, raised in the entry point so it can stop Snakemake and settle."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _raise_interrupted(signum: int, _frame: object) -> None:
    raise _Interrupted(signum)


def _session_members(sid: int) -> list[int]:
    """The live processes of session `sid` (Linux /proc; empty where it is absent)."""
    members: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return members
    for entry in entries:
        if entry.isdigit():
            try:
                if os.getsid(int(entry)) == sid:
                    members.append(int(entry))
            except (ProcessLookupError, PermissionError):
                pass
    return members


def _parent_pid(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return int(stat[stat.rindex(")") + 2:].split()[1])


def _stop_snakemake(proc: subprocess.Popen, grace: float = 2.0) -> None:
    """Stop an interrupted Snakemake run so it exits on its own and releases its lock.

    One SIGINT to its session, as a terminal's Ctrl-C would send, puts
    Snakemake in cancel mode: it schedules nothing more. That does not stop a
    running job: a job process runs its `run:` block in a worker thread and
    waits for it, and `run.py` runs the step's command in its own supervised
    session. So after `grace` seconds the job processes, the session's members
    other than the supervisor and Snakemake itself, are SIGKILLed. Their step
    supervisors then kill the commands (ADR 0026), and Snakemake, its jobs
    failed, exits on its own. A job killed mid-publication leaves its marker,
    which settlement completes.
    """
    sid = proc.pid
    try:
        os.killpg(sid, signal.SIGINT)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.1)
    if proc.poll() is not None:
        return
    keep = {sid} | {pid for pid in _session_members(sid) if _parent_pid(pid) == sid}
    for pid in _session_members(sid):
        if pid not in keep:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def snakemake_env(
    root: Path, extra_env: dict[str, str] | None = None, *, create: bool = True
) -> dict[str, str]:
    """The environment of every Snakemake run: ours, with temp files on the artifact root, not `/tmp` (#312).

    A dry run writes nothing, so it creates nothing: it uses `.tmp` if it is
    there, else the nearest existing directory above it, which is on the
    artifact root's filesystem. A directory that does not exist would send
    Snakemake's `tempfile` probe, and its `tmpdir` resource, back to `/tmp`.
    """
    tmp = paths.entry_point_tmp_dir(root)
    if create:
        tmp.mkdir(parents=True, exist_ok=True)
    else:
        while not tmp.is_dir():
            tmp = tmp.parent
    return {**os.environ, **dict.fromkeys(run.TEMP_VARIABLES, str(tmp)), **(extra_env or {})}


def _run_snakemake(
    argv: list[str], lock_fds: tuple[int, ...], extra_env: dict[str, str] | None = None, *,
    root: Path, inv: Invocation | None = None,
) -> tuple[int, int | None]:
    """Run Snakemake under the parent-death supervisor; return its exit code and any interrupt.

    Snakemake and its jobs get their own session, led by `run.py`'s
    supervisor (ADR 0026): if this process dies, SIGKILL included, the
    supervisor kills the session, so nothing outlives the entry point. The
    supervisor inherits the release locks, so they stay held while Snakemake
    lives. On Ctrl-C or SIGTERM this process ignores further interrupts, stops
    Snakemake (`_stop_snakemake`) and waits for it to exit; settlement then
    restores the records. Snakemake's own SIGTERM handling would wait for
    running jobs to finish, which can take hours.
    """
    liveness_read, liveness_write = os.pipe()
    status_read, status_write = os.pipe()
    env = snakemake_env(root, {run.ENTRY_POINT_PID_ENV: str(os.getpid()), **(extra_env or {})})
    proc = subprocess.Popen(
        run._supervised_command(argv, liveness_read, status_write),
        cwd=snakemake_directory(inv),
        env=env,
        start_new_session=True,
        pass_fds=(liveness_read, status_write, *lock_fds),
    )
    os.close(liveness_read)
    os.close(status_write)
    interrupted: int | None = None
    try:
        try:
            returncode = proc.wait()
        except (KeyboardInterrupt, _Interrupted) as exc:
            interrupted = exc.signum if isinstance(exc, _Interrupted) else signal.SIGINT
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            print(
                f"release: {signal.Signals(interrupted).name} received; stopping Snakemake, "
                "then settling the run",
                file=sys.stderr,
            )
            _stop_snakemake(proc)
            returncode = proc.wait()
    finally:
        os.close(liveness_write)
        status = run._read_exec_status(status_read)
        os.close(status_read)
    if status:
        raise RuntimeError(f"Snakemake could not be started: {status}")
    return returncode, interrupted


def _dry_run(inv: Invocation, registry_root: Path, root: Path, force: bool) -> int:
    """Show the plan and what the guard would do, writing nothing."""
    try:
        requested, left_out = resolve_targets(inv, registry_root)
    except bundle.NotBuildableError as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
        return 0
    try:
        additions = post_additions_of(inv, requested, registry_root, root, force)
    except post_additions.PostAdditionRefused as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
        return 0
    for store_id, assessment in additions:
        print(_dry_run_addition(assessment, registry_root))
    if additions:
        added = dict(additions)
        inv = dataclasses.replace(inv, targets=[t for t in inv.targets if t not in added])
        requested = [store_id for store_id in requested if store_id not in added]
        if not inv.targets:
            return 0
    result = subprocess.run(
        snakemake_argv(
            inv,
            dry_run=True,
            force_run=force_run_files(inv, force, requested, registry_root, root),
        ),
        cwd=snakemake_directory(inv), env=snakemake_env(root, create=False),
        capture_output=True, text=True
    )
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    if result.returncode != 0:
        return result.returncode
    scheduled = scheduled_releases(result.stdout + result.stderr)
    _require_staged_schedule(inv, root, scheduled)
    jobs = scheduled_jobs(result.stdout + result.stderr)
    try:
        bundle.refuse_unbuildable(_bundles(registry_root, (store_id for _, store_id in scheduled)))
    except bundle.NotBuildableError as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
        return result.returncode
    try:
        unchecked = amendment.refuse_changed_bundles(
            requested,
            registry_root=registry_root,
            artifact_root=root,
            forced=run.forced_releases(force, inv.targets),
            held=held_by_live_runs(registry_root, root, selected=inv.staged_store_ids),
        )
    except amendment.AmendmentError as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
        return result.returncode
    for store_id in sorted(unchecked):
        print(
            f"release-dry: {store_id} is held by another run, so its bundle is not checked here; "
            "the real run checks it once it holds the release's lock"
        )
    for refusal in left_out:
        print(f"release-dry: left out of `all`: {refusal}")
    busy = {}
    for _, store_id in scheduled:
        holder = lock_holder(store_id, root)
        if holder is not None:
            busy[store_id] = holder
    for store_id, holder in sorted(busy.items()):
        print(f"release-dry: a run of {store_id} is in progress ({holder}); the real run would refuse")
    # A pending marker under a live run's lock is that run's publication in
    # progress, not one a crash interrupted, whether or not this plan schedules
    # the release (review round 4 of #196).
    for store_id in registered_ids(registry_root, selected=inv.staged_store_ids):
        if store_id in busy or not paths.publication_marker(store_id, root=root).exists():
            continue
        holder = lock_holder(store_id, root)
        if holder is not None:
            print(
                f"release-dry: a run of {store_id} is in progress ({holder}) and is publishing; "
                "it finishes its own publication"
            )
        else:
            print(f"release-dry: the real run first completes the interrupted publication of {store_id}")
    idle = [(r, store_id) for r, store_id in scheduled if store_id not in busy]
    idle_jobs = [(r, store_id, step) for r, store_id, step in jobs if store_id not in busy]
    records = scheduled_records(result.stdout + result.stderr)
    forced = run.forced_releases(force, inv.targets)
    try:
        run.refuse_pending_force_snapshots(idle)
        run.refuse_rebuilding_published_releases(
            idle,
            forced=forced,
            completing=run.completing_own_stores(records, registry_root=registry_root),
        )
    except (run.ForceSnapshotPendingError, run.StoreExistsError) as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
        return result.returncode
    for scheduled_root, store_id in idle:
        if store_id in forced and paths.store_path(store_id, root=scheduled_root).exists():
            print(f"release-dry: the real run would snapshot the records of {store_id} and replace it")
    try:
        identity = runtime.verify_runtime_for_releases(
            idle_jobs,
            registry_root=registry_root,
            scheduled_records=[(r, store_id, record) for r, store_id, record in records if store_id not in busy],
        )
        print(f"release-dry: the real run would use {identity.describe()}")
    except runtime.RuntimeGuardError as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
    try:
        resources.verify_indexed_subsets_for_releases(idle, registry_root=registry_root)
    except (resources.IndexedSubsetRuntimeError, resources.ReferenceResourceError) as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
    try:
        resources.verify_column_maps_for_releases(idle, registry_root=registry_root)
    except resources.ReferenceResourceError as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
    try:
        resources.verify_observed_view_check_for_releases(idle, registry_root=registry_root)
    except resources.ObservedViewCheckRuntimeError as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
    try:
        resources.verify_regions_for_releases(idle, registry_root=registry_root)
    except resources.RegionsTableRuntimeError as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
    try:
        resources.verify_besd_file_sets_for_releases(idle, registry_root=registry_root)
    except resources.BesdFileSetsRuntimeError as exc:
        print(f"release-dry: the real run would refuse:\n{exc}")
    return result.returncode


def post_additions_of(
    inv: Invocation, requested: Iterable[str], registry_root: Path, root: Path, force: bool
) -> list[tuple[str, post_additions.Assessment]]:
    """The named, unforced releases whose post steps this run adds in place (ADR 0044).

    Every unforced release the run requests is assessed, `all`'s too, so one
    the mode takes whose records no longer describe the Store its bundle plans
    is refused (`post_additions.PostAdditionRefused`), whatever Snakemake's
    mtimes would schedule. Only a named one gains steps: `all` never adds, and
    one with nothing to run is left to Snakemake, which settles the edges
    between its post steps and finds nothing to do.
    """
    forced = run.forced_releases(force, inv.targets)
    named = set(inv.targets) - {"all"}
    unforced = [store_id for store_id in dict.fromkeys(requested) if store_id not in forced]
    return [
        (store_id, assessment)
        for store_id, assessment in post_additions.iter_assessments(unforced, registry_root, root)
        if store_id in named and not assessment.up_to_date
    ]


def _dry_run_addition(assessment: post_additions.Assessment, registry_root: Path) -> str:
    """What the real run would do for a release `post_additions` takes."""
    try:
        post_additions.preflight(assessment, registry_root=registry_root, probe=False)
    except post_additions.PostAdditionRefused as exc:
        return f"release-dry: the real run would refuse:\n{exc}"
    return "\n".join([
        f"release-dry: {assessment.store_id} is published; the real run adds its missing post steps in place, "
        "on a reflink copy, with no rebuild (ADR 0044):",
        *assessment.plan_lines(),
    ])


def _add_post_steps(
    inv: Invocation, additions: list[tuple[str, post_additions.Assessment]], registry_root: Path, root: Path
) -> int | None:
    """Add each release's missing post steps in place; an exit code when interrupted, else None.

    The publication finishes as the entry point finishes every publication
    (`finish_publication`): Snakemake's metadata for the release's records is
    cleared before the marker is removed, and recovery repeats both.
    """
    for store_id, assessment in additions:
        names = ", ".join(step.name for step in assessment.steps)
        print(f"release: running {names} on a reflink copy of {store_id}'s published Store (ADR 0044)")
        try:
            record = post_additions.add_post_steps(
                assessment,
                registry_root=registry_root,
                finish=lambda store_id=store_id: finish_publication(inv, store_id, root),
            )
        except staged_publication.Interrupted as exc:
            print(f"release: interrupted; {exc.describe()}", file=sys.stderr)
            return 130
        except KeyboardInterrupt:
            print(f"release: interrupted before {store_id}'s records were snapshotted; nothing was written", file=sys.stderr)
            return 130
        assert record is not None
        print(
            f"release: published {store_id} after {names}, validation {record['status']}; "
            f"the replaced Store is archived at {record['replaced']['archive']}"
        )
    return None


GUARD_ERRORS: tuple[type[BaseException], ...] = (
    bundle.NotBuildableError,
    post_additions.PostAdditionRefused,
    amendment.AmendmentError,
    ReleaseInProgressError,
    run.StoreExistsError,
    run.ForceSnapshotPendingError,
    run.PublicationPendingError,
    register.PublicationError,
    paths.StageIsolationError,
    runtime.RuntimeGuardError,
    resources.IndexedSubsetRuntimeError,
    resources.ObservedViewCheckRuntimeError,
    resources.ReferenceResourceError,
    resources.RegionsTableRuntimeError,
    resources.BesdFileSetsRuntimeError,
    UsageError,
)


def _recover_staged_increment_publications(
    inv: Invocation, requested: list[str], root: Path, locks: ReleaseLocks,
) -> None:
    """Settle committed Increment transitions before comparing bundle and work membership."""
    for store_id in sorted(requested):
        locks.acquire(store_id)
    for store_id in sorted(inv.staged_store_ids or requested):
        marker_path = paths.publication_marker(store_id, root)
        if not os.path.lexists(marker_path):
            continue
        held_before = locks.holds(store_id)
        if not held_before and not locks.try_acquire(store_id):
            continue
        try:
            paths.require_unlinked_stage_path(marker_path, root)
            paths.require_stage_write_path(marker_path, root)
            marker = register.load_publication_marker(store_id, root)
            if marker is not None and "increment" in marker and finish_publication(inv, store_id, root):
                print(f"release: completed the interrupted publication of {store_id}")
        finally:
            if not held_before:
                locks.release(store_id)


def _run(inv: Invocation, registry_root: Path, root: Path, force: bool, locks: ReleaseLocks) -> int:
    """Recovery, preflight, snapshot, the run and settlement, with `locks` taken as needed."""
    # A named release the contract does not let this workflow build is
    # refused before any lock is taken or anything is written (#247).
    requested, left_out = resolve_targets(inv, registry_root)
    for refusal in left_out:
        print(f"release: left out of `all`: {refusal}")
    if inv.stage:
        _recover_staged_increment_publications(inv, requested, root, locks)
    # Refuse a bundle whose plan changed beyond ADR 0037's permitted new
    # `complete` block (#305). Defer an already locked release's check until
    # this run can hold its lock, because that release's records may be changing.
    held = amendment.refuse_changed_bundles(
        requested,
        registry_root=registry_root,
        artifact_root=root,
        forced=run.forced_releases(force, inv.targets),
        held=held_by_live_runs(registry_root, root, selected=inv.staged_store_ids),
    )
    for store_id in sorted({*requested, *held}):
        locks.acquire(store_id)
    amendment.refuse_changed_bundles(
        held,
        registry_root=registry_root,
        artifact_root=root,
        forced=run.forced_releases(force, inv.targets),
        parents=False,
    )
    for message in recover_releases(inv, registry_root, root, locks):
        print(message)
    # A leftover snapshot is refused before the dry run, so an operator sees the
    # refusal and its resolutions, not the IncompleteFilesException it causes.
    run.refuse_pending_force_snapshots([(root, store_id) for store_id in requested])

    # A published release whose recipe declares post steps its records lack
    # gains them in place, with no rebuild; Snakemake never sees it. One whose
    # records no longer describe its bundle's Store is refused here (ADR 0044).
    additions = post_additions_of(inv, requested, registry_root, root, force)
    if additions:
        interrupted = _add_post_steps(inv, additions, registry_root, root)
        if interrupted is not None:
            return interrupted
        added = dict(additions)
        inv = dataclasses.replace(inv, targets=[t for t in inv.targets if t not in added])
        requested = [store_id for store_id in requested if store_id not in added]
        if not inv.targets:
            return 0

    force_run = force_run_files(inv, force, requested, registry_root, root)
    plan = subprocess.run(
        snakemake_argv(inv, dry_run=True, force_run=force_run),
        cwd=snakemake_directory(inv), env=snakemake_env(root, create=False),
        capture_output=True, text=True
    )
    if plan.returncode != 0:
        sys.stdout.write(plan.stdout)
        sys.stderr.write(plan.stderr)
        return plan.returncode
    scheduled = scheduled_releases(plan.stdout + plan.stderr)
    _require_staged_schedule(inv, root, scheduled)
    jobs = scheduled_jobs(plan.stdout + plan.stderr)
    if not scheduled:
        print("release: nothing to be done; every requested release is up to date")
        return 0
    # The unbuilt parent a named child schedules is checked here, once the
    # plan shows it, before the snapshot or any build work (#247).
    bundle.refuse_unbuildable(_bundles(registry_root, (store_id for _, store_id in scheduled)))
    for _, store_id in scheduled:
        locks.acquire(store_id)

    # Pin and capability gate (#218): the runtime this run will execute must be
    # the environment's tracked revision, provide every subcommand the scheduled
    # plans name, and be able to complete every Reference-Completed release's
    # existing parent. Refuse before the snapshot or any build work.
    records = scheduled_records(plan.stdout + plan.stderr)
    identity = runtime.verify_runtime_for_releases(jobs, registry_root=registry_root, scheduled_records=records)
    print(f"release: runtime {identity.describe()}")

    # Declared Indexed Variant Subsets need a runtime capability the tracked pin
    # deliberately predates, and a maintained variant list that matches its
    # declaration. Refuse before the snapshot or any build work (#209).
    # The list is read from the repository that holds the bundle, which the
    # guard derives from `registry_root` (stores #333).
    resources.verify_indexed_subsets_for_releases(scheduled, registry_root=registry_root)
    # A carried Column Map is re-hashed against its binding before any build
    # reads it (#292).
    resources.verify_column_maps_for_releases(scheduled, registry_root=registry_root)
    # A release that completes its own Store gates its swap on the Observed-View
    # Check, which the resolved runtime must provide (#306).
    resources.verify_observed_view_check_for_releases(scheduled, registry_root=registry_root)
    # A Ragged completion inside the regions its bundle records needs a runtime
    # whose `complete-ragged` takes `--regions` (opengwas/opengwasdb#430, #459).
    resources.verify_regions_for_releases(scheduled, registry_root=registry_root)
    # A build of several BESD file sets needs a runtime that takes `--file-sets` (#742).
    resources.verify_besd_file_sets_for_releases(scheduled, registry_root=registry_root)

    stamp = run.utc_stamp()
    snapshots: list[Path] = []
    returncode, interrupted = 1, None
    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.signal(signal.SIGTERM, _raise_interrupted)
    try:
        try:
            snapshots = run.prepare_release_run(
                scheduled,
                forced=run.forced_releases(force, inv.targets),
                stamp=stamp,
                completing=run.completing_own_stores(records, registry_root=registry_root),
                registry_root=registry_root,
                # A job the run will repeat cannot vouch for what it rewrites (#627).
                rerun=records,
            )
            run.fault_boundary("snapshots-taken")
            # The hand-off spares the Snakefile's `onstart` check from probing
            # the same runtime's subcommands again; it still checks the pin.
            child_env = {runtime.VERIFIED_RUNTIME_ENV: identity.handoff()}
            # Only the releases whose jobs it just checked are spared `onstart`'s evidence check (#627).
            preflighted = run.preflighted_schedule(stamp, records)
            if preflighted is not None:
                child_env[run.PREFLIGHTED_SCHEDULE_ENV] = preflighted
            if inv.stage:
                child_env[run.STAGED_REGISTRY_ROOT_ENV] = str(registry_root)
            returncode, interrupted = _run_snakemake(
                snakemake_argv(inv, dry_run=False, extra_config={"release_run": stamp}, force_run=force_run),
                locks.fds(),
                extra_env=child_env,
                root=root,
                inv=inv,
            )
        except (KeyboardInterrupt, _Interrupted) as exc:
            # Interrupted before Snakemake started: any snapshot this run took is
            # its own (the locks are held), and records are untouched.
            interrupted = exc.signum if isinstance(exc, _Interrupted) else signal.SIGINT
            snapshots = [
                p for _, store_id in scheduled
                for p in run.pending_force_snapshots(store_id, root)
                if p.name.endswith(stamp)
            ]
        run.fault_boundary("before-settle")
        # Settlement runs to the end: a second Ctrl-C or SIGTERM must not leave it half done.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            settle(inv, scheduled, snapshots, succeeded=returncode == 0 and interrupted is None)
        except Exception as exc:
            print(
                f"release: the run finished with exit code {returncode}, but settling it failed: {exc}",
                file=sys.stderr,
            )
            return returncode or 1
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
    if interrupted is not None and returncode != 0:
        return 128 + interrupted
    return returncode


def _require_staged_schedule(inv: Invocation, root: Path, scheduled: list[tuple[str, str]]) -> None:
    if inv.staged_store_ids is not None:
        for scheduled_root, store_id in scheduled:
            if Path(scheduled_root) != root or store_id not in inv.staged_store_ids:
                raise paths.StageIsolationError(f"unexpected scheduled release {scheduled_root}/{store_id}")


def _stage_destinations(inv: Invocation) -> tuple[Path, Path]:
    root, registry = paths.staged_roots(inv.config.get("artifact_root"), inv.config.get("registry_root"))
    paths.require_local_stage_links(registry, registry)
    metadata = registry.parent / ".snakemake"
    tmp = paths.entry_point_tmp_dir(root)
    for directory in (metadata, tmp):
        paths.require_local_stage_links(directory, directory, writable=True)
    locks_dir = root / paths.RELEASE_LOCKS_DIRNAME
    paths.require_local_stage_links(locks_dir, locks_dir)
    destinations = [metadata, tmp, locks_dir]
    if inv.resolve_snapshot is None:
        requested, _ = resolve_targets(inv, registry)
        with_parents = _named_releases_and_parents(requested, registry)
    else:
        requested, with_parents = inv.targets, []
    inv.staged_store_ids = frozenset(requested) | frozenset(store_id for store_id, _ in with_parents)
    for store_id in sorted(inv.staged_store_ids):
        paths.require_stage_write_path(paths.release_lock_path(store_id, root), locks_dir)
        paths.require_stage_release_writes(store_id, root, registry)
        artifacts = paths.store_dir(store_id, root=root)
        staged_bundle = registry / store_id
        destinations.extend((artifacts, staged_bundle, staged_bundle / "validation.yaml"))
    for _, loaded in with_parents:
        for step in plan_steps(loaded, artifact_root=root):
            for output in step.outputs:
                destination = registry.parent / output
                paths.require_stage_write_path(destination, root)
                destinations.append(destination)
                if step.name == "variant-reference":
                    partial = run.variant_reference_partial_path(destination)
                    paths.require_stage_write_path(partial, root)
                    destinations.append(partial)
    paths.require_no_serving_aliases(destinations)
    inv.config.update(artifact_root=str(root), registry_root=str(registry))
    return root, registry


def main(argv: Iterable[str]) -> int:
    try:
        inv = parse_invocation(argv)
        force = run.force_requested(inv.config.pop("force", None))
        if inv.stage:
            root, registry_root = _stage_destinations(inv)
        else:
            if paths.serving_paths_configured():
                raise paths.StageIsolationError("serving paths are set; pass --stage with explicit staged paths")
            registry_root = paths.REPO_ROOT / inv.config.get("registry_root", "stores")
            root = paths.artifact_root(inv.config.get("artifact_root"))
    except bundle.NotBuildableError as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 1
    except (UsageError, ValueError) as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 2
    if ", " in str(root):
        print(f"release: the artifact root {root} contains ', ', which the preflight cannot parse", file=sys.stderr)
        return 2
    if inv.resolve_snapshot is not None and force:
        print("release: --resolve-snapshot takes no --config force", file=sys.stderr)
        return 2
    if inv.recover_publication and force:
        print("release: --recover-publication takes no --config force", file=sys.stderr)
        return 2

    locks = _StagedReleaseLocks(root) if inv.stage else ReleaseLocks(root)
    try:
        if inv.dry_run:
            return _dry_run(inv, registry_root, root, force)
        if inv.resolve_snapshot is not None:
            locks.acquire(inv.targets[0])
            print(resolve_snapshot(inv, inv.targets[0], root, inv.resolve_snapshot))
            return 0
        if inv.recover_publication:
            locks.acquire(inv.targets[0])
            print(recover_publication(inv, inv.targets[0], root))
            return 0
        return _run(inv, registry_root, root, force, locks)
    except GUARD_ERRORS as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 1
    finally:
        locks.release_all()


__all__ = [
    "ALLOWED_OPTIONS",
    "ENTRY_POINT_BOUNDARIES",
    "GUARD_ERRORS",
    "Invocation",
    "ReleaseInProgressError",
    "ReleaseLocks",
    "RESERVED_CONFIG_KEYS",
    "SNAKEFILE",
    "SNAKEMAKE_DIRECTORY_ENV",
    "UNSAFE_OPTIONS",
    "SNAPSHOT_RESOLUTIONS",
    "UsageError",
    "correction_pending",
    "finish_publication",
    "held_for_registration",
    "held_shared",
    "held_by_live_runs",
    "lock_holder",
    "main",
    "parse_invocation",
    "post_additions_of",
    "recover_publication",
    "recover_releases",
    "registered_ids",
    "release_outputs",
    "resolve_targets",
    "resolve_snapshot",
    "scheduled_jobs",
    "scheduled_records",
    "scheduled_releases",
    "settle",
    "snakemake_argv",
    "snakemake_directory",
    "staged_history_options",
]
