"""Pre-write runtime guard for the supported Phase A release entry point (#218).

The ordinary release invocation is `pixi run release`. This module is the one
place that proves, *before any artifact is written*, that the `opengwasdb`
runtime that run will actually execute:

* is the engine `pixi.lock` resolves (`ogstores.engine.locked_commit`),
  so a supported run cannot silently follow an ad-hoc executable substituted
  onto `PATH`, and an unprovable identity is refused rather than assumed;
* provides every subcommand the *scheduled* jobs will actually run;
* has explicit CPRA inputs and validation for each scheduled 0.4.0 writer;
* can complete each scheduled Reference-Completed release using a compatible
  parent Store on disk or an eligible parent Store produced in the same run.

The serving writer accepts only supported parent formats for the separate-ID
lineage (opengwas/opengwasdb#247, #381). The 0.4.0 writer requires a 0.4.0
Observed-Only parent in either lineage. The runtime's own `info --format json`
reports the parent's declared format and completion state through the core's
supported interface. Stores uses these declarations for preflight
(`CONTRIBUTING.md`).

The gate is precise about *scheduled* work, because "the id appears in the dry
run" is not the same as "the Store is rebuilt". `workflow/release.py` and the
Snakefile `onstart` pass `(artifact_root, store_id, step)` for every dry-run
job, so:

* a child's parent is gated only when the child's own `complete` step is
  scheduled -- an enhancement-only rerun of an existing completed Store (build
  its HM3 subset, validate, overview) never consults its unused completion
  recipe;
* a 0.4.0 completion can use a preceding `build` in either lineage. The
  distinct parent must stay Observed-Only until the child consumes it, so
  the guard refuses a run that also schedules the distinct parent's
  `complete` job or its replacement publication;
* a parent that is neither on disk nor scheduled to be produced is refused
  loudly rather than left for Snakemake to fail on hours later.

See docs/runtime.md, docs/spec/store-release-workflow.md and ADR 0034.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ogstores import bundle as bundle_module
from ogstores import engine, paths, run
from ogstores.plan import BUILD_PHASE, COMPLETION_PHASE, REGISTER_STEPS, Step, completion_step_name, plan

OPENGWASDB_GIT_URL: str = engine.OPENGWASDB_GIT_URL

#: The Store format every builder and completion of the pinned engine writes, and
#: the one `pixi run engine-update` probes as the format a locked engine writes
#: (`opengwasdb.store.open.CURRENT_FORMAT_VERSION`). `0.2.2` spells an indel's
#: reference allele first (opengwas/opengwasdb#381, ADR 0079); `0.2.3` adds
#: `n_missing_se_out_of_range` to `analyses.tsv` and stores no SE above 65,504
#: (opengwas/opengwasdb#338, ADR 0068). Every build writes `0.2.3`, with or
#: without a Ragged release's `regions.tsv`. It lives in the core, not here;
#: this is the value the guard reports. `0.4.0` is the CPRA format
#: (opengwas/opengwasdb#546), which a writer produces only given `--byte-genome`
#: and `--dbsnp`; with it active the guard requires both, and a validation Step,
#: in every scheduled writer's phase (`_verify_cpra_writers`, #572), and a
#: completion consumes only a 0.4.0 Observed-Only parent. Activated with the
#: switch of the Artifact Root to the 0.4.0 Store Releases (#602).
REQUIRED_FORMAT_VERSION: str = "0.4.0"

#: Every format Reference Completion may consume: `0.2.2`, `0.2.3` and `0.3.0`.
#: A `0.2.2` source completes to `0.2.3` or later, because every completion
#: records `n_missing_se_out_of_range` (opengwas/opengwasdb#338, ADR 0068). A
#: `0.3.0` source is one this engine's rebuild wrote, or one `opengwasdb
#: rewrite-release` derived from a published release and `publish-rewrite`
#: published (ADR 0043); the engine's completion reads both alike. It refuses a
#: `0.2.1`, `0.2.0` or `0.1.0` source and says to rebuild it: completing one
#: would spell the panel's indels sorted beside the Store's own deletions. The
#: converter's `--convert-legacy` output is `0.3.0` and completes (#527); a
#: parent below `0.2.2` that was not rewritten is rebuilt with this engine
#: (docs/runtime.md).
WRITABLE_FORMAT_VERSIONS: frozenset[str] = frozenset({"0.2.2", "0.2.3", "0.3.0"})

#: Command the guard probes in addition to those a scheduled plan names, for the
#: completion-parent format gate.
INFO_COMMAND: str = "info"

#: A Snakemake dry-run job: `(artifact_root, store_id, step)`. `step` is None
#: for jobs with no `step` wildcard (`build_manifest`, `register`).
ScheduledJob = tuple[str, str, str | None]

DEFAULT_PROBE_TIMEOUT_SECONDS: float = 60.0

#: Set by the release entry point for the Snakemake run it starts, to
#: `RuntimeIdentity.handoff()` of the runtime it has just verified. The
#: Snakefile's `onstart` check then skips the `--help` probes the entry point
#: already made, for the same executable at the same revision; it still checks
#: the pin itself. A direct `snakemake` run has no hand-off and probes them all.
VERIFIED_RUNTIME_ENV: str = "OGSTORES_VERIFIED_RUNTIME"

_STORE_PRODUCING_STEPS: frozenset[str] = frozenset({"build", "complete"})


class RuntimeGuardError(RuntimeError):
    """A scheduled run would use a runtime this release workflow refuses."""


class RuntimeCapabilityError(RuntimeGuardError):
    """The resolved `opengwasdb` does not provide a command a scheduled plan needs."""


class RuntimeRevisionError(RuntimeGuardError):
    """The resolved `opengwasdb` is not the tracked, provable pin."""


class CompletionParentFormatError(RuntimeGuardError):
    """A scheduled completion cannot use the parent its run will supply."""


@dataclass(frozen=True)
class RuntimeIdentity:
    """The resolved runtime a run will use, recorded before the run starts."""

    executable: str
    revision: str
    version: str
    pinned_revision: str
    format_version: str
    #: The subcommands this verification found the runtime provides.
    commands: tuple[str, ...] = ()

    def describe(self) -> str:
        """One line an operator can copy into a run note or issue comment."""
        return (
            f"opengwasdb {self.version} revision {self.revision} at {self.executable} "
            f"(pinned {self.pinned_revision}; writes format {self.format_version})"
        )

    def handoff(self) -> str:
        """The `VERIFIED_RUNTIME_ENV` value that passes this verification to `onstart`."""
        return json.dumps(
            {"executable": self.executable, "revision": self.revision, "commands": list(self.commands)}
        )


def _handed_off_commands(handoff: str | None, *, executable: str, revision: str) -> frozenset[str]:
    """The commands a hand-off verified for this executable at this revision; none otherwise.

    A hand-off for another executable or revision, or one that does not parse,
    verifies nothing, so every command is probed as if there were none.
    """
    if not handoff:
        return frozenset()
    try:
        verified = json.loads(handoff)
        if verified["executable"] != executable or verified["revision"] != revision:
            return frozenset()
        return frozenset(str(command) for command in verified["commands"])
    except (ValueError, TypeError, KeyError):
        return frozenset()


def _probe_command(executable: str, command: str, timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS) -> bool:
    """Return True when `opengwasdb <command> --help` succeeds."""
    if not executable or executable == run.UNAVAILABLE:
        return False
    try:
        result = subprocess.run(
            [str(executable), command, "--help"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _probe_commands(executable: str, commands: Iterable[str], timeout: float) -> frozenset[str]:
    """The `commands` that `opengwasdb <command> --help` answers, each probed once.

    Each probe starts the runtime's interpreter and imports its CLI, so they run
    side by side rather than one after another.
    """
    distinct = sorted(set(commands))
    if not distinct:
        return frozenset()
    with ThreadPoolExecutor(max_workers=len(distinct)) as pool:
        answered = pool.map(lambda command: _probe_command(executable, command, timeout=timeout), distinct)
        return frozenset(command for command, ok in zip(distinct, answered) if ok)


def _read_completion_parent(
    executable: str,
    store_path: Path,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> tuple[str, str | None]:
    """Read the declared format and completion state through `opengwasdb info --format json`.

    Raises `CompletionParentFormatError` (not a bare subprocess error) when the
    runtime cannot report the parent, because completion cannot be proven safe.
    """
    try:
        result = subprocess.run(
            [str(executable), INFO_COMMAND, str(store_path), "--format", "json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CompletionParentFormatError(
            f"cannot inspect the existing parent Store {store_path} with "
            f"{executable!r}: {exc}"
        ) from exc
    if result.returncode != 0:
        raise CompletionParentFormatError(
            f"cannot inspect the existing parent Store {store_path} with "
            f"{executable!r}: opengwasdb info exited {result.returncode}: "
            f"{(result.stderr or result.stdout).strip()}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise CompletionParentFormatError(
            f"cannot inspect the existing parent Store {store_path}: "
            f"opengwasdb info did not return JSON: {result.stdout.strip()!r}"
        ) from exc
    format_version = payload.get("format_version")
    if not isinstance(format_version, str) or not format_version:
        raise CompletionParentFormatError(
            f"cannot inspect the existing parent Store {store_path}: "
            f"opengwasdb info reported no format_version: {result.stdout.strip()!r}"
        )
    state = payload.get("completion_state")
    return format_version, state if isinstance(state, str) else None


def normalize_scheduled(scheduled: Iterable[tuple]) -> list[ScheduledJob]:
    """Normalize `(root, store_id)` or `(root, store_id, step)` dry-run jobs.

    An item without a step is a job that has no CLI step (`build_manifest`,
    `column_map`, `register`) or a caller that did not supply one; see
    `resolve_scheduled_steps` for how an unknown step set is handled.
    """
    jobs: list[ScheduledJob] = []
    for item in scheduled:
        if len(item) == 2:
            jobs.append((str(item[0]), str(item[1]), None))
        elif len(item) == 3:
            step = item[2]
            jobs.append((str(item[0]), str(item[1]), None if step is None else str(step)))
        else:
            raise ValueError(
                f"scheduled job must be (root, store_id) or (root, store_id, step), not {item!r}"
            )
    return jobs


def _planned_steps(store_id: str, *, registry_root: Path | str, artifact_root: Path | str | None):
    return plan(bundle_module.load(store_id, registry_root=registry_root), artifact_root=artifact_root)


def required_commands_for_release(
    store_id: str, *, registry_root: Path | str, artifact_root: Path | str | None = None
) -> list[str]:
    """Every distinct `opengwasdb` subcommand one release's plan can name."""
    commands: list[str] = []
    for step in _planned_steps(store_id, registry_root=registry_root, artifact_root=artifact_root):
        command = step.argv[1] if len(step.argv) > 1 else ""
        if command and command not in commands:
            commands.append(command)
    return commands


def commands_for_scheduled_steps(
    store_id: str,
    steps: Iterable[str],
    *,
    registry_root: Path | str,
    artifact_root: Path | str | None = None,
) -> list[str]:
    """The `opengwasdb` subcommands the named planned steps will actually run."""
    planned = {
        step.name: step
        for step in _planned_steps(store_id, registry_root=registry_root, artifact_root=artifact_root)
    }
    commands: list[str] = []
    for name in steps:
        planned_step = planned.get(name)
        if planned_step is None:
            continue
        command = planned_step.argv[1] if len(planned_step.argv) > 1 else ""
        if command and command not in commands:
            commands.append(command)
    return commands


def completion_parents_for_release(
    store_id: str, *, registry_root: Path | str, artifact_root: Path | str | None = None
) -> list[str]:
    """Parent Store ids a Reference-Completed release's plan would complete."""
    loaded = bundle_module.load(store_id, registry_root=registry_root)
    steps = plan(loaded, artifact_root=artifact_root)
    if not any(step.name == "complete" for step in steps):
        return []
    return [loaded.derived_from] if loaded.derived_from else []


def _steps_by_store(jobs: Iterable[ScheduledJob]) -> dict[tuple[str, str], set[str]]:
    """The resolved step names per `(root, store_id)`, ignoring step-less jobs."""
    by_store: dict[tuple[str, str], set[str]] = {}
    for root, store_id, step in jobs:
        by_store.setdefault((root, store_id), set())
        if step is not None:
            by_store[(root, store_id)].add(step)
    return by_store


def _produces_store(jobs: Iterable[ScheduledJob]) -> set[tuple[str, str]]:
    """`(root, store_id)` pairs with a scheduled `build` or `complete` job."""
    return {
        (root, store_id)
        for root, store_id, step in jobs
        if step in _STORE_PRODUCING_STEPS
    }


def _verify_cpra_writers(
    bundle: bundle_module.Bundle, planned: list[Step], scheduled: set[str] | None
) -> None:
    """Check scheduled 0.4.0 writers, or every possible writer in a coarse plan."""
    validation_phases = {
        step.phase for step in planned if step.name in {"validate", completion_step_name("validate")}
    }
    for step in planned:
        if step.name not in _STORE_PRODUCING_STEPS:
            continue
        if scheduled is not None and step.name not in scheduled:
            continue
        if not bundle_module.declared_reference_pins(bundle, step.name):
            raise RuntimeGuardError(
                f"Release {bundle.store_id}: {step.name}.options must declare --byte-genome "
                f"and --dbsnp to write Store format {REQUIRED_FORMAT_VERSION}."
            )
        if step.phase not in validation_phases:
            raise RuntimeGuardError(
                f"Release {bundle.store_id}: {step.name} writes Store format {REQUIRED_FORMAT_VERSION} "
                "and requires post.validate to be enabled."
            )


def _pinned_engine(executable: str | None, lock: Path | None) -> tuple[engine.EngineIdentity, str]:
    try:
        expected = engine.locked_commit(lock)
    except engine.EnginePinError as exc:
        raise RuntimeRevisionError(str(exc)) from exc
    ran = engine.identify(executable)
    refusal = engine.mismatch(ran, expected)
    if refusal is not None:
        if ran.executable == run.UNAVAILABLE:
            raise RuntimeCapabilityError(refusal)
        raise RuntimeRevisionError(refusal)
    return ran, expected


def verify_runtime_for_commands(
    commands: Iterable[str], *, executable: str | None = None, lock: Path | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> engine.EngineIdentity:
    """Require the locked executable and the exact command surface of a dedicated route."""
    ran, expected = _pinned_engine(executable, lock)
    required = set(commands)
    missing = sorted(required - _probe_commands(ran.executable, required, timeout=timeout))
    if missing:
        raise RuntimeCapabilityError(
            f"the locked opengwasdb {expected} at {ran.executable!r} does not provide "
            f"{', '.join(missing)}"
        )
    return ran


def verify_runtime_for_releases(
    scheduled: Iterable[tuple],
    *,
    registry_root: Path | str,
    scheduled_records: Iterable[tuple[str, str, str | None]] = (),
    executable: str | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    handoff: str | None = None,
    lock: Path | None = None,
) -> RuntimeIdentity:
    """Verify the runtime, scheduled writer requirements, and completion parents.

    `scheduled` is the Snakemake dry run's jobs, `(artifact_root, store_id)` or
    `(artifact_root, store_id, step)`. For a 0.4.0 pin, a two-item request
    checks every possible writer when the same release has no named steps.
    A possible `complete` job for a distinct parent counts as a conflict.
    If both forms are supplied for one release, the named steps define the
    writer check. `scheduled_records` identifies ordinary registration and
    replacement publication even when neither Store writer is scheduled.
    Every check happens before the entry point snapshots anything or a build
    writes a Store. The returned `RuntimeIdentity` is what the run records
    as its runtime.

    `handoff` is the entry point's `RuntimeIdentity.handoff()`, which the
    Snakefile's `onstart` check receives through `VERIFIED_RUNTIME_ENV`. Its
    commands are not probed again when it names this executable at this
    revision. The pin is checked either way: the executable's own commit must
    be the one `lock` (the repository's `pixi.lock` by default) resolves.
    """
    raw_jobs = list(scheduled)
    jobs = normalize_scheduled(raw_jobs)
    ran, expected = _pinned_engine(executable, lock)
    resolved, revision, version = ran.executable, ran.commit, ran.version

    # A scheduled step may run over records another engine wrote: re-running
    # `validate`, adding an Indexed Variant Subset, `rho` or `overview` under a
    # newer engine of the same format is allowed, and `register` records every
    # engine the phase used (#410). Only a step that continues another engine's
    # output, a completion checkpoint, is held to that engine
    # (`run.resume_argv_for_completion`). Parent format compatibility is
    # checked independently below.

    steps_by_store = _steps_by_store(jobs)
    legacy_producers = _produces_store(jobs)
    coarse_stores = {(str(job[0]), str(job[1])) for job in raw_jobs if len(job) == 2}

    # Required commands come only from scheduled steps. A store with no resolved
    # step (only build_manifest/register scheduled) needs no capability; a
    # caller that gave no step at all is treated conservatively and probed for
    # its whole plan.
    commands: dict[str, list[str]] = {}
    for (root, store_id), steps in steps_by_store.items():
        if steps:
            commands[store_id] = commands_for_scheduled_steps(
                store_id, sorted(steps), registry_root=registry_root, artifact_root=root
            )
        else:
            commands[store_id] = required_commands_for_release(
                store_id, registry_root=registry_root, artifact_root=root
            )

    cpra_runtime = REQUIRED_FORMAT_VERSION == "0.4.0"
    accepted_formats = {REQUIRED_FORMAT_VERSION} if cpra_runtime else WRITABLE_FORMAT_VERSIONS
    build_register = REGISTER_STEPS[BUILD_PHASE]
    completion_register = REGISTER_STEPS[COMPLETION_PHASE]
    publication_records: set[tuple[str, str, str | None]] = set()
    if cpra_runtime:
        publication_records = {
            (root, store_id, record)
            for root, store_id, record in scheduled_records
            if record in (build_register, completion_register)
        }
    completion_parents: dict[tuple[str, str], str] = {}
    for (root, store_id), steps in steps_by_store.items():
        loaded = bundle_module.load(store_id, registry_root=registry_root)
        planned = plan(loaded, artifact_root=root)
        # None represents a coarse schedule whose plan may run any writer.
        # With named steps (or step-less jobs such as register), the 0.4.0
        # guard checks only the writers that will run.
        scheduled_steps = steps or None
        if cpra_runtime:
            scheduled_steps = None if not steps and (root, store_id) in coarse_stores else steps
            _verify_cpra_writers(loaded, planned, scheduled_steps)
        if scheduled_steps is not None and "complete" not in scheduled_steps:
            continue
        if not any(step.name == "complete" for step in planned):
            continue

        same_id = cpra_runtime and loaded.completes_own_store
        parent_id = store_id if same_id else loaded.derived_from
        if parent_id:
            completion_parents[(root, store_id)] = parent_id

    parents_to_inspect: dict[tuple[str, str], str] = {}
    for (root, store_id), parent_id in completion_parents.items():
        parent_key = (root, parent_id)
        if cpra_runtime:
            if parent_id != store_id and (
                parent_key in completion_parents or (root, parent_id, completion_register) in publication_records
            ):
                # The child depends on the parent's register record. A separate
                # completion can publish at that same Store path, including a
                # retry that starts at replacement publication.
                job = "complete" if parent_key in completion_parents else completion_register
                raise CompletionParentFormatError(
                    f"Release {store_id} requires Observed-Only parent {parent_id}, whose "
                    f"`{job}` job can run in this schedule. Run the child while that "
                    "parent is still Observed-Only, or use an Observed-Only source release."
                )
            if "build" in steps_by_store.get(parent_key, set()):
                continue
        if cpra_runtime or parent_key not in legacy_producers:
            parents_to_inspect[(root, store_id)] = parent_id
        if INFO_COMMAND not in commands[store_id]:
            commands[store_id].append(INFO_COMMAND)

    required = {command for store_commands in commands.values() for command in store_commands}
    handed_off = required & _handed_off_commands(handoff, executable=resolved, revision=revision)
    provided = handed_off | _probe_commands(resolved, required - handed_off, timeout=timeout)
    identity = RuntimeIdentity(
        executable=resolved,
        revision=revision,
        version=version,
        pinned_revision=expected,
        format_version=REQUIRED_FORMAT_VERSION,
        commands=tuple(sorted(provided)),
    )

    missing: dict[str, list[str]] = {}
    for store_id, store_commands in commands.items():
        for command in store_commands:
            if command not in provided:
                missing.setdefault(store_id, []).append(command)
    if missing:
        details = "; ".join(
            f"{store_id} needs {', '.join(sorted(set(cmds)))}"
            for store_id, cmds in sorted(missing.items())
        )
        raise RuntimeCapabilityError(
            f"the resolved opengwasdb runtime at {resolved!r} (revision {revision!r}) "
            f"does not provide every required capability: {details}. Install the "
            f"repository's locked engine (pixi.lock commit {expected}) and re-run; never "
            "substitute a different executable."
        )

    for (root, store_id), parent_id in sorted(parents_to_inspect.items()):
        parent_store = paths.store_path(parent_id, root=root)
        if (root, parent_id, build_register) in publication_records:
            # Ordinary registration publishes the staged Store when it exists.
            staged_parent = paths.partial_store_path(parent_id, root=root)
            if staged_parent.is_dir():
                parent_store = staged_parent
        if not parent_store.is_dir():
            if cpra_runtime:
                raise CompletionParentFormatError(
                    f"Release {store_id} requires Observed-Only parent {parent_id} for completion, "
                    f"but no Store exists at {parent_store} and no `build` step for "
                    f"{parent_id} is scheduled. Schedule the parent build with the "
                    f"pinned {REQUIRED_FORMAT_VERSION} writer."
                )
            raise CompletionParentFormatError(
                f"Release {store_id} is Reference-Completed from parent {parent_id}, but "
                f"no Store exists at {parent_store} and no `build`/`complete` step for "
                f"{parent_id} is scheduled in this run. Schedule the parent build first "
                "(lineage does this automatically) or correct `derived_from`."
            )
        format_version, completion_state = _read_completion_parent(resolved, parent_store, timeout=timeout)
        if format_version in accepted_formats:
            if cpra_runtime and completion_state != "observed_only":
                raise CompletionParentFormatError(
                    f"Release {store_id} would complete from parent {parent_id} at {parent_store}, "
                    f"which reports completion_state={completion_state!r}. Completion requires "
                    f"a {REQUIRED_FORMAT_VERSION} Observed-Only parent. Use an Observed-Only "
                    "source release or schedule a parent build with the pinned engine."
                )
            continue
        if cpra_runtime:
            raise CompletionParentFormatError(
                f"Release {store_id} would complete from parent {parent_id} at {parent_store}, "
                f"which is format_version={format_version!r}. Completion with the pinned engine "
                f"requires a {REQUIRED_FORMAT_VERSION} Observed-Only parent. "
                "Rebuild the parent from source with this engine before completing the release."
            )
        accepted = " or ".join(sorted(accepted_formats))
        raise CompletionParentFormatError(
            f"Release {store_id} is Reference-Completed from parent {parent_id}, whose "
            f"existing Store at {parent_store} is format_version={format_version!r}. The "
            f"pinned engine completes only a {accepted} Store (an indel's reference "
            "allele is spelt first from 0.2.2, opengwas/opengwasdb#381) and refuses an "
            "older one. Rebuild the parent with this engine, or rewrite it to 0.3.0 and "
            "publish it with `publish-rewrite`, then complete that release. See "
            "docs/runtime.md; upgrading the runtime does not convert, rebuild or "
            "requalify an existing Store."
        )

    return identity


__all__ = [
    "CompletionParentFormatError",
    "INFO_COMMAND",
    "OPENGWASDB_GIT_URL",
    "REQUIRED_FORMAT_VERSION",
    "WRITABLE_FORMAT_VERSIONS",
    "RuntimeCapabilityError",
    "RuntimeGuardError",
    "RuntimeIdentity",
    "RuntimeRevisionError",
    "ScheduledJob",
    "VERIFIED_RUNTIME_ENV",
    "commands_for_scheduled_steps",
    "completion_parents_for_release",
    "normalize_scheduled",
    "required_commands_for_release",
    "verify_runtime_for_releases",
]
