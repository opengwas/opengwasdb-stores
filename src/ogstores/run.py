"""Execute one Step, record it, and enforce staged release transaction safety.

Runs the argv, captures stdout/stderr/timing/exit status, and writes
`records/<step>.json` including the argv as executed and the exact `opengwasdb`
revision actually used -- which `register` later compares against `plan()`'s
planned argv, so drift between what was documented and what ran is caught.

Staged release transaction lifecycle (ADR 0022, ADR 0023):
* Staged isolation: All release execution steps ('build' / 'complete' -> 'top-hits'
  -> 'rho' -> 'clump' -> 'overview' -> 'validate') execute against `store.opengwasdb.partial`.
* Variant-reference pre-stage (#145/#147): 'variant-reference' is not store-producing
  and takes no staging rewrite. If its declared destination already exists at runtime
  no subprocess runs and a success record is written with `skipped: true`; otherwise
  `extract-variant-reference` writes to a staged sibling that is atomically renamed
  into place on success and removed on failure, so a partial artifact is never left
  behind to satisfy a later existence check.
* Exact canonical destination rewriting: planned argv targets `store.opengwasdb`;
  `rewrite_argv_for_staging()` rewrites the single target store token/substring to
  `store.opengwasdb.partial` during execution while preserving parent inputs. A
  completion-phase step of a release that completes its own Store (ADR 0037) names
  the published Store and the staged one with the same token; the argument its Step
  marks as the published Store (`published_store_arg`) is left as it is.
* Completion resume (#305, #627): before a fresh `complete-dense` or `complete-hybrid`
  starts, its planned argv is recorded (`paths.completion_start_path`). An interrupted
  one leaves its checkpoint beside the staged Store; the next `complete` runs
  `complete-dense-resume` or `complete-hybrid-resume` from it
  (`resume_argv_for_completion`) when that record holds the argv planned now, and
  refuses, naming the difference, when it does not or there is none.
* Increment resume (#647): `increment_execution.decide_attempt` judges what an
  interrupted Increment build or completion left against the start record
  `execute_step(increment_start=...)` writes before its engine launches, and
  `execute_step(increment_resume=True)` runs the engine's own resume
  (`increment_resume_argv`).
* Rejection of invalid paths: Non-canonical equivalent tokens, embedded substrings,
  symlinks (both live and dangling), or non-directories are rejected before execution via lstat/no-follow.
* Publication gating: Publication is permitted ONLY on the terminal 'validate' step
  (or via explicit `publish_store()` which asserts a successful 'validate' record
  exists). Premature publication or publication on plans lacking 'validate' is rejected.
* Force timing: Staging in `store.opengwasdb.partial` is permitted beside an existing
  final Store without force; `force=True` is required only at terminal publication.
  The entry point (`ogstores.release`) refuses, before Snakemake starts, a run
  that would rebuild a published release unless it was named with
  `--config force=1` (`prepare_release_run`, #195).
* Forced replacement (#195): the entry point snapshots the release's records first,
  and restores them if the run fails before publishing (`settle_force_snapshots`).
  Publication itself is `register.complete_publication`'s transaction. A replaced
  Store is renamed into `replaced/<UTC>/`, never deleted, and so is a `.backup`
  that crash recovery finds; an archive failure is raised, never swallowed.
* Zero contamination: Any failed or interrupted step leaves any pre-existing final
  Store and `validation.yaml` completely untouched without needing whole-Store copying.
  A failed new release leaves no final Store.
* Process group isolation: Commands launch in an isolated session/group
  (`start_new_session=True`) led by a small supervisor (`ogstores._pdeath_supervisor`).
  On timeout, SIGINT, or nonzero exit, the process group PGID is terminated and
  reaped to prevent orphaned workers from continuing to write; SIGTERM is followed
  by a grace window before SIGKILL, and the supervisor absorbs the group's SIGTERM
  rather than escalating so this module's sequence stays authoritative. The
  supervisor also holds the read end of a parent-liveness pipe whose write end only
  this process holds, so an abrupt death of this process (SIGKILL included) makes the
  supervisor SIGKILL the detached group instead of leaving it running (external
  cgroups/containers are still required if processes escape the group via setsid).
* Step.name security: Step names are validated against an allowlist and strictly
  reject path separators ('/', '\\') or '..' traversal.
* Preflight failure records: Safely representable errors during preflight write a failed
  record (`success: false`) before raising.
* Staging normalization rule (#117): Planned argv contains `<root>/<store_id>/store.opengwasdb`;
  executed argv contains `<root>/<store_id>/store.opengwasdb.partial`. Registration (#115/#117)
  reconciles planned vs executed argv by normalizing this single target Store path.

It does not read a step's output back, interpret it, or re-validate it (ADR 0023).

See docs/spec/store-release-workflow.md and ADRs 0022, 0023, 0026.
"""

from __future__ import annotations

import datetime
import difflib
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from ogstores import engine, paths, release_identity
from ogstores.bundle import (
    INDEXED_SUBSET_STEP_PREFIX,
    STORE_PRODUCING_STEPS,
    Bundle,
    is_valid_indexed_subset_name,
)
from ogstores.bundle import load as load_bundle
from ogstores.plan import (
    BUILD_PHASE,
    COMPLETION_PHASE,
    COMPLETION_STEP_PREFIX,
    OBSERVED_VIEW_CHECK_COMMAND,
    OBSERVED_VIEW_CHECK_STEP,
    OBSERVED_VIEW_VERDICT_FILENAME,
    REGISTER_STEPS,
    Step,
    completion_step_name,
    plan,
)

VARIANT_REFERENCE_STEP: str = "variant-reference"
#: `opengwasdb rewrite-release`, and the step `ogstores.publish_rewrite` records it as (#533).
REWRITE_RELEASE_STEP: str = "rewrite-release"
#: `opengwasdb extract-observed`, and the check of what it wrote (`ogstores.recomplete`).
EXTRACT_OBSERVED_STEP: str = "extract-observed"
EXTRACTION_CHECK_STEP: str = "extraction-check"
# The completion phase of a release that completes its own Store names its
# post steps and its register apart from the build phase's (ADR 0037).
VALID_STEP_NAMES: frozenset[str] = frozenset({
    "build",
    "complete",
    "variant-reference",
    "top-hits",
    "rho",
    "clump",
    "overview",
    "validate",
    # The in-place route's recount of a completed Hybrid's top-hit counts (#532).
    "recount-top-hits",
    *(completion_step_name(name) for name in ("rho", "clump", "overview", "validate", "recount-top-hits")),
    OBSERVED_VIEW_CHECK_COMMAND,
    OBSERVED_VIEW_CHECK_STEP,
    OBSERVED_VIEW_VERDICT_FILENAME,
    *REGISTER_STEPS.values(),
    # A rewrite `ogstores.publish_rewrite` records from the operator's evidence (#533).
    REWRITE_RELEASE_STEP,
    # A completed release's observed view, extracted and checked before it is completed again.
    EXTRACT_OBSERVED_STEP,
    EXTRACTION_CHECK_STEP,
    "unknown",
})
_INCREMENT_NAME = re.compile(r"increment-([0-9]{4})-(build|complete|observed-view-check|splice|splice-plan)")
#: The engine commands an Increment's step may run: a build and a completion have one for each layout
#: whose Store the engine splices (opengwasdb ADR 0112, ADR 0125).
INCREMENT_COMMANDS: Mapping[str, tuple[str, ...]] = {
    "build": ("build-hybrid", "build-dense-vcf"),
    "complete": ("complete-hybrid", "complete-dense"),
    "observed-view-check": (OBSERVED_VIEW_CHECK_COMMAND,),
    "splice": ("splice-release",),
    "splice-plan": ("splice-release",),
}
#: The Increment build that keeps a checkpoint. A Dense build keeps none, so an interrupted one starts again.
_CHECKPOINTED_BUILD: str = "build-hybrid"
#: The flag that makes it continue from that checkpoint, which no plan names.
CONTINUE_BUILD: str = "--resume"

UNAVAILABLE: str = engine.UNAVAILABLE
is_exact_commit_hash = engine.is_exact_commit_hash

# Bootstrap for the isolated-group supervisor (ogstores._pdeath_supervisor),
# which imports `ogstores` from the environment it is installed in (#257).
# argv layout after the code string: <liveness-fd> <exec-status-fd> <command...>.
_SUPERVISOR_BOOTSTRAP: str = (
    "import sys; "
    "liveness_fd, exec_status_fd, *cmd = sys.argv[1:]; "
    "from ogstores._pdeath_supervisor import main; "
    "raise SystemExit(main(cmd, int(liveness_fd), int(exec_status_fd)))"
)


# Test-only fault injection at the named boundaries of a publication (#195).
# Each holds a comma-separated list of boundary names.
KILL_AT_ENV: str = "OGSTORES_TEST_KILL_AT"
KILL_GROUP_AT_ENV: str = "OGSTORES_TEST_KILL_GROUP_AT"
PAUSE_AT_ENV: str = "OGSTORES_TEST_PAUSE_AT"
PAUSE_FILE_ENV: str = "OGSTORES_TEST_PAUSE_FILE"
# Set by the entry point for the Snakemake run it starts, so a job knows whose
# run it belongs to (and a whole-stack test kill can reach the entry point).
ENTRY_POINT_PID_ENV: str = "OGSTORES_ENTRY_POINT_PID"
# The release entry point's resolved staged registry for the completion handoff (#567).
STAGED_REGISTRY_ROOT_ENV: str = "OGSTORES_STAGED_REGISTRY_ROOT"
# The schedule the entry point's preflight checked, bound to its run (`preflighted_schedule`, #627).
PREFLIGHTED_SCHEDULE_ENV: str = "OGSTORES_PREFLIGHTED_SCHEDULE"
# Its longest value, about a thousand releases, well inside one environment string's limit;
# a longer schedule is handed off as none, and `onstart` checks every release again.
PREFLIGHTED_SCHEDULE_MAX: int = 65536


def fault_boundary(name: str) -> None:
    """A named point between two durable steps, where tests inject faults (#195).

    Test-only, through environment variables that hold comma-separated names:
    - `OGSTORES_TEST_KILL_AT`: this process exits there with status 137, as
      SIGKILL would leave it, with no `finally`, hook or cleanup;
    - `OGSTORES_TEST_KILL_GROUP_AT`: the whole stack is SIGKILLed, as a host
      or terminal crash would kill it: the entry point (named by
      `OGSTORES_ENTRY_POINT_PID`) first, then this process's group;
    - `OGSTORES_TEST_PAUSE_AT`: this process writes its pid to the file named
      by `OGSTORES_TEST_PAUSE_FILE`, and waits there until that file is
      removed, so a test can act while a run is live.
    None of them is set outside the test suites.
    """
    if name in os.environ.get(KILL_AT_ENV, "").split(","):
        os._exit(137)
    if name in os.environ.get(KILL_GROUP_AT_ENV, "").split(","):
        entry_point = os.environ.get(ENTRY_POINT_PID_ENV)
        if entry_point and int(entry_point) != os.getpid():
            try:
                os.kill(int(entry_point), signal.SIGKILL)
            except ProcessLookupError:
                pass
        os.killpg(os.getpgrp(), signal.SIGKILL)
    if name in os.environ.get(PAUSE_AT_ENV, "").split(","):
        pause_file = Path(os.environ[PAUSE_FILE_ENV])
        pause_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
        while pause_file.exists():
            time.sleep(0.1)


class PublicationPendingError(RuntimeError):
    """Raised when a release has a publication that has not finished (`publication.json`)."""

    pass


class StoreExistsError(FileExistsError):
    """Raised when target Store artifact already exists and force=False."""

    pass


class ResumeRefusedError(ValueError):
    """Raised when an interrupted completion's checkpoint may not be resumed (#305, #253, #410).

    A refusal changes nothing: `execute_step` writes no record for it, so the
    interrupted run's record, the start record and the checkpoint stay as they
    were, and a later run under the right engine or plan can still resume.
    """


class UnmarkedVariantReferenceError(ValueError):
    """Raised when a provided Variant Reference predates the record of the lift's re-orientation.

    opengwasdb v0.6.0 renamed an artifact's routing column from `source_keys`
    to `routed_source_keys` when it added `reoriented_keys`, and every reader
    there refuses an artifact that still names `source_keys`
    (`UnmarkedArtifactError`, opengwas/opengwasdb#354). Such a file at the
    pre-stage's destination is therefore not a provided reference: the
    executor refuses it, writing a failed record and running nothing, rather
    than record a successful skip that the build then refuses. It deletes
    nothing either, because the destination may be a reference it was handed
    (ADR 0031).
    """


class StepExecutionError(RuntimeError):
    """Raised when a Step execution fails (nonzero exit, missing command, or publication failure)."""

    def __init__(self, message: str, result: StepResult) -> None:
        super().__init__(message)
        self.result = result


class MissingCommandError(StepExecutionError, FileNotFoundError):
    """Raised when the step executable command cannot be found."""

    pass


@dataclass(frozen=True)
class StepResult:
    """Captured result of executing one Step."""

    step: str
    store_id: str
    exit_code: int
    success: bool
    start_time: str
    end_time: str
    elapsed_seconds: float
    argv: list[str]
    planned_argv: list[str]
    inputs: list[str]
    outputs: list[str]
    opengwasdb_rev: str
    opengwasdb_version: str
    opengwasdb_executable: str
    stdout: str
    stderr: str
    record_path: str
    published_store: str | None = None
    skipped: bool = False
    skip_reason: str | None = None
    #: A gated completion step's evidence (`release_identity.bind_evidence`, #627): the
    #: producer's receipt, or the content a later step received and left.
    evidence: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert result to a JSON-serializable dictionary for records/<step>.json."""
        record = asdict(self)
        if record["evidence"] is None:
            del record["evidence"]
        return record


def validate_step_name(name: str) -> str:
    """Validate a step name against the allowlist and path-traversal rules.

    A fixed name must be in :data:`VALID_STEP_NAMES`. A declared Indexed Variant
    Subset (#209) is allowed as ``indexed-subset-<name>``, where ``<name>`` is a
    valid subset name. A completion phase's subset step is
    ``completion-indexed-subset-<name>`` (ADR 0037). ADR 0045 also
    reserves the four-digit Increment's supported Step names.
    """
    if not isinstance(name, str) or "/" in name or "\\" in name or ".." in name:
        raise ValueError(
            f"Invalid step name {name!r}; must be one of {sorted(VALID_STEP_NAMES)} "
            f"or '{INDEXED_SUBSET_STEP_PREFIX}<name>', and contain no path "
            "separators or traversal sequences."
        )
    if name in VALID_STEP_NAMES or _INCREMENT_NAME.fullmatch(name):
        return name
    subset_step = name.removeprefix(COMPLETION_STEP_PREFIX)
    if subset_step.startswith(INDEXED_SUBSET_STEP_PREFIX):
        subset_name = subset_step[len(INDEXED_SUBSET_STEP_PREFIX):]
        if is_valid_indexed_subset_name(subset_name):
            return name
    raise ValueError(
        f"Invalid step name {name!r}; must be one of {sorted(VALID_STEP_NAMES)} "
        f"or '{INDEXED_SUBSET_STEP_PREFIX}<name>', and contain no path "
        "separators or traversal sequences."
    )


def _increment_output_paths(
    step: Step, store_id: str, root: Path, number: str, phase: str, *, resuming: bool = False,
) -> list[Path]:
    """Check the Increment's exact argv before executing it without ordinary staging rewrites.

    A resumed build or completion (`increment_resume_argv`) finds what its
    checkpointed run wrote outside its destination, the build's Admission
    Record, and continues it; its destination still must not exist.
    """
    work = paths.work_dir(store_id, root) / "increments" / number
    store = paths.store_dir(store_id, root) / "increments" / number
    published = paths.store_path(store_id, root)
    partial = paths.partial_store_path(store_id, root)
    observed = store / "observed.opengwasdb"
    completed = store / "completed.opengwasdb"
    admission = work / "admission"
    verdict = work / OBSERVED_VIEW_VERDICT_FILENAME

    def pinned_flag(flag: str, value: Path) -> bool:
        positions = [i for i, arg in enumerate(step.argv[4:], 4) if arg.partition("=")[0] == flag]
        return (
            len(positions) == 1
            and step.argv[positions[0]:positions[0] + 2] == [flag, str(value)]
        )

    if step.argv[:1] != ["opengwasdb"] or step.argv[1] not in INCREMENT_COMMANDS[phase]:
        raise ValueError(f"{step.name}: invalid Increment command")
    if any(arg.partition("=")[0] in {"--overwrite", "--resume", "--prove-only"} for arg in step.argv[4:]):
        raise ValueError(f"{step.name}: Increment cannot overwrite, resume or run a separate proof")
    plan_flags = [arg for arg in step.argv[4:] if arg.partition("=")[0] == "--plan"]
    if plan_flags != (["--plan"] if phase == "splice-plan" else []):
        raise ValueError(f"{step.name}: Increment splice plan and execution are separate steps")
    if phase == "build":
        source, destination = work / "analyses.tsv", observed
        outputs = [destination, admission]
        if not pinned_flag("--increment-of", published) or not pinned_flag("--admission-record", admission):
            raise ValueError(f"{step.name}: invalid Increment parent or admission path")
    elif phase == "complete":
        source, destination, outputs = observed, completed, [completed]
        parent_flags = {"--increment-of", "--byte-genome", "--dbsnp"}
        needs_parent = any(arg.partition("=")[0] in parent_flags for arg in step.argv[4:])
        if needs_parent and not pinned_flag("--increment-of", published):
            raise ValueError(f"{step.name}: invalid Increment Completion parent")
    elif phase == "observed-view-check":
        source, destination, outputs = observed, completed, [verdict]
        if not pinned_flag("--output", verdict):
            raise ValueError(f"{step.name}: invalid Increment Observed-View Check output")
    else:
        source, destination = published, partial
        outputs = [] if phase == "splice-plan" else [partial]
        if any(arg.partition("=")[0] == "--add" for arg in step.argv[4:]):
            if not pinned_flag("--add", completed):
                raise ValueError(f"{step.name}: invalid completed Increment path")
            paths.require_unlinked_stage_path(completed, root)
    if step.argv[2:4] != [str(source), str(destination)] or step.outputs != outputs:
        raise ValueError(f"{step.name}: invalid Increment input or destination")

    protected = set(step.inputs) | {source, published}
    if phase == "observed-view-check":
        paths.require_unlinked_stage_path(completed, root)
        protected.add(completed)
    for parent in (source, published):
        paths.require_unlinked_stage_path(parent, root)
    for out in outputs:
        if out in protected:
            raise ValueError(f"{step.name}: Increment output {out} is also an input")
        paths.require_unlinked_stage_path(out, root)
        if os.path.lexists(out) and not (resuming and out == admission):
            raise ValueError(f"{step.name}: Increment destination {out} already exists")
    return outputs


def increment_resume_argv(step: Step, destination: Path) -> list[str]:
    """The engine's own resume of an Increment's interrupted build or completion (#647).

    `build-hybrid --resume` restates the planned argv, and the engine refuses
    any parameter or input that differs from the ones its checkpoint records;
    `complete-hybrid-resume <checkpoint>` takes them all from the checkpoint,
    with only `--n-workers` passed on, as an ordinary completion's resume;
    `complete-dense-resume` is the same. `build-dense-vcf` keeps no checkpoint.
    """
    command = step.argv[1]
    if command == _CHECKPOINTED_BUILD:
        return [*step.argv, CONTINUE_BUILD]
    if command in INCREMENT_COMMANDS["complete"]:
        resume = [step.argv[0], RESUMES[command], str(paths.checkpoint_beside(destination))]
        for i, token in enumerate(step.argv):
            if token.split("=", 1)[0] in _RESUME_PASSES_ON:
                resume.extend([token] if "=" in token else step.argv[i:i + 2])
        return resume
    raise ValueError(f"{step.name}: {command} keeps no checkpoint to resume; it starts again")


def continued_build_argv(step: Step, argv: list[str]) -> list[str]:
    """`argv`, a Store's `build-hybrid`, continuing from its checkpoint: the engine refuses a changed parameter or input."""
    if step.name != "build" or argv[1:2] != [_CHECKPOINTED_BUILD]:
        raise ValueError(f"{step.name}: {' '.join(argv[1:2])} keeps no checkpoint to continue from")
    return [*argv, CONTINUE_BUILD]


def increment_resumes(step: Step) -> bool:
    """Whether an interrupted run of an Increment's `step` leaves a checkpoint its engine resumes."""
    return step.argv[1] in (_CHECKPOINTED_BUILD, *INCREMENT_COMMANDS["complete"])


def get_opengwasdb_executable(cmd: str = "opengwasdb", env: Mapping[str, str] | None = None) -> str:
    """Return the absolute path of the opengwasdb executable or 'unavailable'."""
    return engine.find_executable(cmd, env=env)


def get_opengwasdb_revision(
    executable: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """The exact commit `executable`'s install records; the in-process engine's without one."""
    if executable is None:
        return engine.in_process().commit
    return engine.executable_commit(executable, env)


def get_opengwasdb_version(
    executable: str | None = None, env: Mapping[str, str] | None = None
) -> str:
    """The version `executable`'s install records; the in-process engine's without one."""
    if executable is None:
        return engine.in_process().version
    return engine.executable_version(executable, env)


def is_store_producing_step(step: Step) -> bool:
    """Return True if `step` creates a new Store (i.e. 'build' or 'complete')."""
    return step.name in STORE_PRODUCING_STEPS


def _lstat_exists(p: Path) -> bool:
    """Return True if path exists in directory table (including live or dangling symlinks)."""
    try:
        os.lstat(p)
        return True
    except (FileNotFoundError, ProcessLookupError):
        return False


def _assert_real_directory(p: Path, name: str) -> None:
    """Ensure path is a real directory and not a symlink (both live and dangling)."""
    try:
        st = os.lstat(p)
    except (FileNotFoundError, ProcessLookupError):
        return

    if stat.S_ISLNK(st.st_mode) or os.path.islink(p):
        raise ValueError(f"{p} is a symlink; symlinks are prohibited")
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"{name} artifact at {p} must be a directory")


def _preflight_paths(store_id: str, root: Path) -> None:
    """Preflight check release directory, partial, target, and backup with lstat no-follow."""
    s_dir = paths.store_dir(store_id, root=root)
    _assert_real_directory(s_dir, "store directory")
    _assert_real_directory(paths.partial_store_path(store_id, root=root), "partial store")
    _assert_real_directory(paths.store_path(store_id, root=root), "target store")
    _assert_real_directory(s_dir / "store.opengwasdb.backup", "backup store")


def rewrite_argv_for_staging(
    step: Step,
    store_id: str,
    artifact_root: Path | str = paths.DEFAULT_ARTIFACT_ROOT,
) -> list[str]:
    """Rewrite target store references in argv to store.opengwasdb.partial for staged transactions.

    Strictly validates destination tokens and substrings:
    - Requires exactly one occurrence of the canonical target Store path for every release step.
    - Replaces exact target store path occurrences with the canonical partial store path.
    - Replaces embedded target path occurrences (e.g. `--flag=/data/.../store.opengwasdb`).
    - Rejects missing or multiple ambiguous destination tokens before execution.
    - Rejects non-canonical equivalent path tokens (relative paths, trailing slashes) before execution.
    - Preserves parent store paths and non-target arguments verbatim.
    - Leaves the argument a completion-phase step marks as the release's own
      published Store (`Step.published_store_arg`, ADR 0037) as it is. It is
      the same canonical token as the destination, so it must be that token
      exactly, and is not counted among the destinations.
    """
    validate_step_name(step.name)
    target_store = paths.store_path(store_id, root=artifact_root)
    partial_store = paths.partial_store_path(store_id, root=artifact_root)

    target_str = str(target_store)
    partial_str = str(partial_store)
    target_resolved = target_store.resolve()

    published_arg = step.published_store_arg
    if published_arg is not None and (
        not 0 <= published_arg < len(step.argv) or step.argv[published_arg] != target_str
    ):
        raise ValueError(
            f"Step {step.name!r} for {store_id} marks argument {published_arg} as the published "
            f"Store it reads, but that argument is not {target_str!r}: {step.argv}"
        )

    rewritten: list[str] = []
    replacement_count = 0

    for index, token in enumerate(step.argv):
        if index == published_arg:
            rewritten.append(token)
            continue
        val = token.split("=", 1)[1] if token.startswith("-") and "=" in token else token

        is_equivalent = False
        try:
            is_equivalent = (Path(val).resolve() == target_resolved)
        except Exception:
            pass

        if is_equivalent:
            if val != target_str:
                raise ValueError(
                    f"Step {step.name!r} for {store_id} contains non-canonical equivalent destination "
                    f"token {token!r}; expected exact canonical token {target_str!r}"
                )
            if token == target_str:
                rewritten.append(partial_str)
            else:
                prefix = token.split("=", 1)[0] + "="
                rewritten.append(prefix + partial_str)
            replacement_count += 1
        else:
            rewritten.append(token)

    if replacement_count == 0:
        raise ValueError(
            f"Step {step.name!r} for {store_id} is missing expected canonical destination "
            f"token {target_str!r} in argv: {step.argv}"
        )
    if replacement_count > 1:
        raise ValueError(
            f"Step {step.name!r} for {store_id} contains multiple ({replacement_count}) ambiguous "
            f"matches for destination token {target_str!r} in argv: {step.argv}"
        )

    return rewritten


def argv_change(before: list[str], now: list[str]) -> str:
    """The token runs that differ between two argv, each with the flag it belongs to."""
    changes: list[str] = []
    matcher = difflib.SequenceMatcher(a=before, b=now, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old, new = before[i1:i2], now[j1:j2]
        if i1 > 0 and before[i1 - 1].startswith("-") and not (old or new)[0].startswith("-"):
            old, new = [before[i1 - 1], *old], [before[i1 - 1], *new]
        changes.append(f"`{' '.join(old) or 'nothing'}` became `{' '.join(new) or 'nothing'}`")
    return "; ".join(changes)


COMPLETE_DENSE: str = "complete-dense"
COMPLETE_HYBRID: str = "complete-hybrid"
#: The engine command that resumes each checkpointing completion: a 0.4.0
#: `complete-hybrid` checkpoints beside its destination as `complete-dense`
#: does, and refuses a fresh start while that checkpoint stands (#627).
RESUMES: Mapping[str, str] = release_identity.RESUMED_COMPLETIONS
# A resume command takes the checkpoint and, besides it, only how many
# workers to run (opengwasdb CLI). A planned `--n-workers` is passed on, so a
# resumed completion runs as the plan asked; it sets how the work runs, not
# what it computes.
_RESUME_PASSES_ON: tuple[str, ...] = ("--n-workers",)


def _started_completion(store_id: str, root: Path | str) -> dict[str, Any]:
    """What this workflow recorded when it started the completion whose checkpoint exists, or {}."""
    try:
        recorded = json.loads(paths.completion_start_path(store_id, root=root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return recorded if isinstance(recorded, dict) else {}


def _started_completion_argv(store_id: str, root: Path | str) -> list[str] | None:
    """The planned argv this workflow recorded when it started the completion whose checkpoint exists."""
    argv = _started_completion(store_id, root).get("planned_argv")
    return argv if isinstance(argv, list) else None


def _phase_record_engines(step: Step, store_id: str, root: Path | str) -> dict[str, str]:
    """`{record: the engine commit it names}` for each step record of `step`'s phase on disk (#410).

    A completion phase's records are `complete` and the `completion-` ones; a
    build phase's are the others (`plan.COMPLETION_STEP_PREFIX`, ADR 0037). A
    file that is not a step's record is not one of them. A record naming no
    engine maps to what it names, `unavailable` when nothing, so the caller
    sees it rather than skipping it.
    """
    records_dir = paths.record_path(store_id, step.name, root=root).parent
    engines: dict[str, str] = {}
    for record_p in sorted(records_dir.glob("*.json")):
        name = record_p.stem
        try:
            validate_step_name(name)
        except ValueError:
            continue
        completion_named = name.startswith(COMPLETION_STEP_PREFIX)
        in_phase = (completion_named or name == step.name) if step.phase == COMPLETION_PHASE else not completion_named
        if name == "unknown" or _INCREMENT_NAME.fullmatch(name) or not in_phase:
            continue
        record = load_record(store_id, name, root=root) or {}
        engines[name] = str(record.get("opengwasdb_rev") or UNAVAILABLE)
    return engines


def _require_phase_engine(
    step: Step, store_id: str, root: Path | str, checkpoint: Path, current: str
) -> None:
    """Refuse to resume a checkpoint whose start record names no engine, unless its phase's records prove it (#410).

    Such a start record was written before the engine was recorded. Its
    checkpoint is resumed only when every step record of the phase names one
    engine and that engine is the one installed: the records are then the only
    evidence of which engine started it, and they agree.
    """
    recorded = _phase_record_engines(step, store_id, root)
    named = set(recorded.values())
    if len(named) == 1 and engine.is_exact_commit_hash(current) and named == {current}:
        return
    listed = "; ".join(f"{name}: {commit}" for name, commit in sorted(recorded.items()))
    evidence = f"The records name {listed}" if listed else "The phase has no step record"
    only = next(iter(named)) if len(named) == 1 else None
    remedy = (
        f"Install opengwasdb {only} (check out the pixi.lock that names it and `pixi install`), "
        "or `--config force=1` discards the checkpoint and rebuilds the release."
        if only is not None and engine.is_exact_commit_hash(only)
        else "`--config force=1` discards the checkpoint and rebuilds the release."
    )
    raise ResumeRefusedError(
        f"Step {step.name!r} for {store_id} would resume the checkpoint {checkpoint}, whose start record "
        f"({paths.completion_start_path(store_id, root=root)}) names no engine: it was written before "
        f"the engine was recorded. It resumes only when every step record of its {step.phase} phase names "
        f"one engine and that engine is installed. {evidence}; the installed engine is "
        f"opengwasdb {current}. Nothing was resumed. {remedy}"
    )


def resume_argv_for_completion(
    step: Step,
    executed_argv: list[str],
    store_id: str,
    artifact_root: Path | str,
    env: Mapping[str, str] | None = None,
    inputs: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Resume an interrupted `complete-dense` or 0.4.0 `complete-hybrid` from its checkpoint, or return its argv (#305, #627).

    `complete-dense` keeps a checkpoint beside the staged Store it writes
    (`paths.completion_checkpoint_path`) and refuses to start while one
    exists. Completion takes hours at UKB-B scale, so an interrupted one is
    resumed, not restarted, with `complete-dense-resume <checkpoint>`, which
    takes every parameter from the checkpoint. `execute_step` records the
    step's planned argv before it starts a fresh `complete-dense`
    (`paths.completion_start_path`), so a checkpoint is resumed only when that
    record holds the argv planned now. A different plan, or a checkpoint this
    workflow has no record of starting, is refused, naming it, and nothing
    runs. Only stores' own planned argv is compared: no `opengwasdb` option or
    checkpoint key is interpreted here (ADR 0023). An unforced run never
    discards a checkpoint, even for a planned `--overwrite`; a forced run's
    preflight does (`prepare_release_run`). `register` accepts the
    substitution and records the release as resumed. The checkpoint is resumed
    only by the engine that started it, as the record names it (#253). A start
    record written before the engine was recorded (#410) resumes only when
    every step record of the step's phase names one engine and that engine is
    the one installed (`_require_phase_engine`).

    A 0.4.0 `complete-hybrid` checkpoints beside its destination in the same
    place, and is resumed the same way with `complete-hybrid-resume` (#627):
    from the plan, and so the `--release-id`, it started from, by the engine
    that started it, which a gated rule also holds to the review receipt, on
    the input content it started from. Its start record must name its engine,
    and no refusal of it offers `force`, which would rebuild a release whose
    identity is pinned. A gated start has just read every input (`inputs`), and that
    reading is compared, so the parent Store and references are read once.
    """
    checkpoint = paths.completion_checkpoint_path(store_id, root=artifact_root)
    command = executed_argv[1] if len(executed_argv) > 1 else None
    if step.name != "complete" or command not in RESUMES or not _lstat_exists(checkpoint):
        return executed_argv
    # A Hybrid completion's identity is held by `release_identity` (#627): its
    # checkpoint is the operator's to resolve, never discarded by `force`.
    dense = command == COMPLETE_DENSE
    discard = " `--config force=1` discards it and rebuilds the release." if dense else (
        " The checkpoint is kept for its operator."
    )
    started = _started_completion_argv(store_id, artifact_root)
    if started is None:
        raise ResumeRefusedError(
            f"Step {step.name!r} for {store_id} finds the checkpoint {checkpoint}, but this workflow has no "
            f"record of starting it ({paths.completion_start_path(store_id, root=artifact_root)}): it was "
            f"made outside this workflow, or by an older one. Nothing was resumed.{discard}"
        )
    if started != list(step.argv):
        raise ResumeRefusedError(
            f"Step {step.name!r} for {store_id} would resume the checkpoint {checkpoint}, but it was started "
            f"from another plan: {argv_change(started, list(step.argv))}. Nothing was resumed.{discard}"
        )
    started_record = _started_completion(store_id, artifact_root)
    current = engine.executable_commit(get_opengwasdb_executable(executed_argv[0], env=env), env)
    started_by = started_record.get("opengwasdb_rev")
    if "opengwasdb_rev" not in started_record and dense:
        _require_phase_engine(step, store_id, artifact_root, checkpoint, current)
    elif started_by != current:
        written = f"opengwasdb {started_by}" if started_by else "an engine its start record does not name"
        raise ResumeRefusedError(
            f"Step {step.name!r} for {store_id} would resume the checkpoint {checkpoint}, which "
            f"{written} started, under opengwasdb {current}. One completion is written by one engine. "
            "Nothing was resumed. "
            + ("Install the engine that started it, or `--config force=1` discards "
               "the checkpoint and rebuilds the release." if dense else "The checkpoint is kept for its operator.")
        )
    if step.evidence_rule is not None:
        # The engine that started a gated completion is held to the review as the one starting it now.
        try:
            release_identity.require_reviewed_producer(
                step.evidence_rule, str(started_by), use=f"resume {store_id}'s {command} from {checkpoint}",
            )
        except release_identity.ReleaseIdentityError as exc:
            raise ResumeRefusedError(str(exc)) from exc
    # Same argv is not same data: the inputs must be the content it started from (#627).
    try:
        release_identity.require_same_inputs(
            started_record, step.inputs, use=f"resume {store_id}'s completion from {checkpoint}", now=inputs,
        )
    except release_identity.ReleaseIdentityError as exc:
        raise ResumeRefusedError(str(exc)) from exc
    resume = [executed_argv[0], RESUMES[command], str(checkpoint)]
    for i, token in enumerate(executed_argv):
        name = token.split("=", 1)[0]
        if name in _RESUME_PASSES_ON:
            resume.extend([token] if "=" in token else executed_argv[i:i + 2])
    return resume


def variant_reference_partial_path(target: Path | str) -> Path:
    """Sibling path a variant-reference extraction writes before atomic rename.

    The declared destination is never written directly: a failed or interrupted
    extraction must not leave a file that a later run's existence check would
    mistake for a provided reference (#147). The staged name is deterministic so
    `register` can normalise the executed argv back to the planned argv.
    """
    target_p = Path(target)
    return target_p.with_name(f"{target_p.name}.partial")


#: The routing column of a Variant Reference artifact `extract-variant-reference`
#: wrote before opengwasdb v0.6.0, which renamed it `routed_source_keys`
#: (opengwas/opengwasdb#354). Its presence alone is what the engine refuses.
UNMARKED_VARIANT_REFERENCE_COLUMN = "source_keys"


def variant_reference_columns(path: Path | str) -> list[str] | None:
    """The column names of a Variant Reference's header, read as opengwasdb reads them, or None.

    opengwasdb opens a name ending `.gz`, `.bgz` or `.bgzf` as gzip and takes a
    first line holding a tab as the header, each name without a leading `#`;
    any other first line begins a plain ALID list, which has no header. A file
    that cannot be read that far is None too: whether it is a usable reference
    is the engine's judgement, which the build makes when it reads it, so the
    executor refuses only what it can name.
    """
    path = Path(path)
    gzipped = path.name.lower().endswith((".gz", ".bgz", ".bgzf"))
    try:
        with (gzip.open(path, "rt", encoding="utf-8") if gzipped else path.open(encoding="utf-8")) as handle:
            first = handle.readline()
    except (OSError, EOFError, UnicodeDecodeError, zlib.error):
        return None
    if "\t" not in first:
        return None
    return [field.lstrip("#").strip() for field in first.rstrip("\n").split("\t")]


def refuse_unmarked_variant_reference(step_name: str, target: Path | str) -> None:
    """Refuse a provided Variant Reference whose header names the pre-v0.6.0 routing column (#354 there)."""
    columns = variant_reference_columns(target)
    if columns is None or UNMARKED_VARIANT_REFERENCE_COLUMN not in columns:
        return
    raise UnmarkedVariantReferenceError(
        f"Step {step_name!r}: the variant reference {target} was extracted by an opengwasdb "
        f"before v0.6.0. Its header names the routing column `{UNMARKED_VARIANT_REFERENCE_COLUMN}`, "
        "which opengwasdb renamed `routed_source_keys` when it began recording the lift's "
        "re-orientation in `reoriented_keys` (opengwas/opengwasdb#354), and every reader at the "
        "pinned engine refuses it (UnmarkedArtifactError). It is not used as provided, nothing "
        "was run, and the file is left as it is: delete it so this step extracts it again, or "
        "replace it with one extracted by the pinned engine."
    )


def rewrite_argv_for_variant_reference(step: Step, target: Path | str) -> list[str]:
    """Rewrite the extraction's `--output-path` to its staged sibling path.

    Exactly one `--output-path` token (space- or `=`-separated) is required; a
    missing or ambiguous destination is rejected before execution.
    """
    partial = variant_reference_partial_path(target)
    rewritten: list[str] = []
    replacement_count = 0
    i = 0
    argv = step.argv
    while i < len(argv):
        token = argv[i]
        if token == "--output-path" and i + 1 < len(argv):
            rewritten.extend([token, str(partial)])
            replacement_count += 1
            i += 2
            continue
        if token.startswith("--output-path="):
            rewritten.append(f"--output-path={partial}")
            replacement_count += 1
            i += 1
            continue
        rewritten.append(token)
        i += 1

    if replacement_count == 0:
        raise ValueError(
            f"Step {step.name!r} is missing a '--output-path' destination in argv: {argv}"
        )
    if replacement_count > 1:
        raise ValueError(
            f"Step {step.name!r} contains multiple ({replacement_count}) ambiguous "
            f"'--output-path' destinations in argv: {argv}"
        )
    return rewritten


def _remove_path_if_exists(p: Path) -> None:
    """Best-effort removal of a staged file or symlink, never following links."""
    try:
        if os.path.islink(p):
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)
        elif _lstat_exists(p):
            p.unlink()
    except Exception:
        pass


def fsync_dir(dir_path: Path) -> None:
    """Best-effort fsync of a directory to persist directory metadata on POSIX."""
    try:
        fd = os.open(str(dir_path), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass


def record_text(record_data: dict[str, Any]) -> str:
    """A step record as it is written: indented JSON in key order, with a final newline.

    `tools/relocate_store.py` writes moved records back with this, so a
    relocated record differs from the original only in the paths it moved (#331).
    """
    return json.dumps(record_data, indent=2, sort_keys=False) + "\n"


def write_record_atomically(record_data: dict[str, Any], record_p: Path) -> None:
    """Atomically write record_data to record_p using a temp file + os.replace."""
    record_p.parent.mkdir(parents=True, exist_ok=True)
    temp_p = record_p.with_name(f".{record_p.name}.tmp.{os.getpid()}.{time.time_ns()}")
    payload = record_text(record_data)
    with open(temp_p, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp_p, record_p)
    fsync_dir(record_p.parent)


def read_record(record_p: Path) -> dict[str, Any] | None:
    """A step record, None only when there is no such file (#533).

    A record that exists but is not a readable JSON object raises ValueError,
    naming it: read as missing, a register record would make its published
    phase look unpublished (#305). `load_record` is the lenient reader.
    """
    try:
        record = json.loads(record_p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"the record {record_p} cannot be read: {exc}") from exc
    if not isinstance(record, dict):
        raise ValueError(f"the record {record_p} is not a JSON object")
    return record


def _recover_pending_backup(store_id: str, root: Path) -> None:
    """Recover a `store.opengwasdb.backup` left by an interrupted `publish_store(force=True)`.

    A backup that belongs to a pending `register` publication (its
    `publication.json` exists) is not touched here: only `complete_publication`
    knows which way that one goes, and the entry point runs it first (#195).
    Otherwise a backup with no Store is put back, and a backup beside a
    published Store is archived under `replaced/<UTC>/`, never deleted. A
    failure is raised, not swallowed.
    """
    target_p = paths.store_path(store_id, root=root)
    backup_p = paths.backup_store_path(store_id, root=root)

    _assert_real_directory(backup_p, "backup store")
    _assert_real_directory(target_p, "target store")
    if not _lstat_exists(backup_p):
        return
    marker = paths.publication_marker(store_id, root=root)
    if _lstat_exists(marker):
        raise PublicationPendingError(
            f"{backup_p} belongs to the pending publication {marker}; "
            "`pixi run release` completes it before anything else runs"
        )

    if not _lstat_exists(target_p):
        # Interrupted after moving target -> backup but before publishing partial.
        backup_p.rename(target_p)
        fsync_dir(target_p.parent)
    else:
        # The new Store was published but the old one never archived.
        archived = target_p.parent / paths.REPLACED_DIRNAME / utc_stamp() / target_p.name
        if _lstat_exists(archived):
            raise FileExistsError(f"Cannot archive {backup_p}: {archived} already exists")
        archived.parent.mkdir(parents=True, exist_ok=True)
        backup_p.rename(archived)
        fsync_dir(archived.parent)
        fsync_dir(target_p.parent)


def _safe_publish_partial_store(
    partial_p: Path,
    target_p: Path,
    backup_p: Path,
    force: bool = False,
    archive_dir: Path | str | None = None,
) -> None:
    """Safely publish partial_p to target_p with rollback protection, backup, and fsync.

    A forced replacement keeps the old Store: once the new one is in place, the
    old one is renamed into `archive_dir` (default `replaced/<UTC>/` beside the
    target), and nothing deletes it (#195).
    """
    _assert_real_directory(partial_p, "partial store")
    _assert_real_directory(target_p, "target store")
    _assert_real_directory(backup_p, "backup store")

    if not _lstat_exists(partial_p):
        raise FileNotFoundError(f"Partial store artifact does not exist at {partial_p}")

    target_p.parent.mkdir(parents=True, exist_ok=True)
    fsync_dir(target_p.parent)

    if _lstat_exists(target_p):
        if not force:
            raise StoreExistsError(
                f"Target store already exists at {target_p}. Set force=True to replace."
            )
        archive = (
            Path(archive_dir)
            if archive_dir is not None
            else target_p.parent / paths.REPLACED_DIRNAME / utc_stamp()
        )
        archived_store = archive / target_p.name
        if _lstat_exists(archived_store):
            raise FileExistsError(
                f"Refusing to replace {target_p}: its archive {archived_store} already exists"
            )
        try:
            target_p.rename(backup_p)
            fsync_dir(target_p.parent)
            partial_p.rename(target_p)
            fsync_dir(target_p.parent)
        except BaseException as exc:
            # Rollback: restore backup if target_p is missing
            if _lstat_exists(backup_p) and not _lstat_exists(target_p):
                try:
                    backup_p.rename(target_p)
                    fsync_dir(target_p.parent)
                except Exception:
                    pass
            raise RuntimeError(
                f"Failed to replace existing store at {target_p}: {exc}"
            ) from exc

        # Archive the old Store. target_p is already published, so a failure here
        # is raised, not swallowed: the old Store stays at backup_p, nothing claims
        # an archive it is not in, and _recover_pending_backup archives it later (#195).
        try:
            archive.mkdir(parents=True, exist_ok=True)
            backup_p.rename(archived_store)
            fsync_dir(archive)
            fsync_dir(target_p.parent)
        except Exception as exc:
            raise RuntimeError(
                f"Published {target_p}, but could not archive the Store it replaced: it "
                f"remains at {backup_p} and is archived when the next step starts ({exc})"
            ) from exc
    else:
        partial_p.rename(target_p)
        fsync_dir(target_p.parent)


def _terminate_process_group(
    pgid: int,
    proc: subprocess.Popen[str] | None,
    timeout: float = 2.0,
) -> tuple[str, str]:
    """Terminate, kill, and reap the entire process group spawned by proc.

    Note: POSIX process groups isolate processes spawned in the session. Processes
    that double-fork with setsid() escape group signals; containment of such processes
    requires external cgroup/container isolation.
    """
    stdout_extra = ""
    stderr_extra = ""

    # 1. SIGTERM whole process group
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    if proc is not None:
        try:
            out, err = proc.communicate(timeout=timeout)
            stdout_extra = out or ""
            stderr_extra = err or ""
        except (subprocess.TimeoutExpired, BaseException):
            # 2. SIGKILL whole process group on timeout, non-zero exit, or interruption
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                out, err = proc.communicate(timeout=1.0)
                stdout_extra = out or ""
                stderr_extra = err or ""
            except Exception:
                pass
    else:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass

    return stdout_extra, stderr_extra


def load_record(
    store_id: str,
    step_name: str,
    root: Path | str = paths.DEFAULT_ARTIFACT_ROOT,
) -> dict[str, Any] | None:
    """Read a step execution record from `records/<step_name>.json` if it exists."""
    try:
        validate_step_name(step_name)
    except ValueError:
        return None
    p = paths.record_path(store_id, step_name, root=root)
    if not p.is_file():
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def publish_store(
    store_id: str,
    artifact_root: Path | str = paths.DEFAULT_ARTIFACT_ROOT,
    force: bool = False,
    archive_dir: Path | str | None = None,
) -> Path:
    """Atomically publish a validated staging store (store.opengwasdb.partial) to final store.opengwasdb.

    Requires that a successful 'validate' execution record exists for this release.
    With `force=True` an existing final Store is replaced and archived under
    `archive_dir` (default `replaced/<UTC>/`), never deleted (#195).
    """
    paths.require_valid_store_id(store_id)
    resolved_root = Path(artifact_root)

    # Validate that a successful validation record exists before publishing
    val_rec = load_record(store_id, "validate", root=resolved_root)
    if not val_rec or not val_rec.get("success") or val_rec.get("exit_code") != 0:
        raise ValueError(
            f"Cannot publish store for {store_id}: missing successful 'validate' record in records/."
        )

    target_p = paths.store_path(store_id, root=resolved_root)
    partial_p = paths.partial_store_path(store_id, root=resolved_root)
    backup_p = paths.store_dir(store_id, root=resolved_root) / "store.opengwasdb.backup"

    _preflight_paths(store_id, resolved_root)
    _recover_pending_backup(store_id, resolved_root)
    _safe_publish_partial_store(partial_p, target_p, backup_p, force=force, archive_dir=archive_dir)
    return target_p


class ForceSnapshotPendingError(RuntimeError):
    """Raised when a release still holds the records snapshot of an unfinished forced run."""

    pass


_FORCE_ON: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FORCE_OFF: frozenset[str] = frozenset({"", "0", "false", "no", "off", "none"})


def utc_stamp(when: datetime.datetime | None = None) -> str:
    """A forced run's UTC stamp, `YYYYMMDDTHHMMSSZ`: sortable and safe in a path (#195)."""
    moment = when or datetime.datetime.now(datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def utc_timestamp(when: datetime.datetime | None = None) -> str:
    """The UTC time a step record holds, ISO 8601 ending `Z`: `2026-11-25T15:02:14.123456Z`."""
    moment = when or datetime.datetime.now(datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def force_requested(value: Any) -> bool:
    """Read the workflow's `force` config value, refusing anything that is not a clear yes or no."""
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in _FORCE_ON:
        return True
    if text in _FORCE_OFF:
        return False
    raise ValueError(f"--config force={value!r} is not a yes or no; use force=1 to replace a release")


def forced_releases(value: Any, targets: Iterable[str]) -> frozenset[str]:
    """The releases a `--config force=1` run may replace: the ids named as its targets (#195).

    Force reaches only what the operator named. A release scheduled only as a
    dependency, or through `all`, is still refused if it is published.
    """
    if not force_requested(value):
        return frozenset()
    return frozenset(str(t) for t in targets if paths.is_valid_store_id(str(t)))


def _scheduled_releases(scheduled: Iterable[tuple[Path | str, str]]) -> list[tuple[Path, str]]:
    return sorted({
        (Path(root), store_id) for root, store_id in scheduled if paths.is_valid_store_id(store_id)
    }, key=lambda pair: (pair[1], str(pair[0])))


def pending_force_snapshots(store_id: str, root: Path | str) -> list[Path]:
    """Records snapshots a forced run of this release left behind (#195)."""
    store_dir_p = paths.store_dir(store_id, root=root)
    if not store_dir_p.is_dir():
        return []
    return sorted(store_dir_p.glob(f"{paths.FORCE_SNAPSHOT_PREFIX}*"))


def refuse_pending_force_snapshots(scheduled: Iterable[tuple[Path | str, str]]) -> None:
    """Refuse any run of a release that still holds an unfinished forced run's snapshot (#195).

    A snapshot outlives its run only when the run never finished its hooks, for
    example after SIGKILL. Whether `records/` then describes the Store beside it
    is a question for an operator, so nothing runs for that release until one
    resolves the snapshot.
    """
    leftovers = [
        (store_id, root, snapshot)
        for root, store_id in _scheduled_releases(scheduled)
        for snapshot in pending_force_snapshots(store_id, root)
    ]
    if not leftovers:
        return
    lines = []
    for store_id, root, snapshot in leftovers:
        lines.append(
            f"  {store_id}: {snapshot}\n"
            f"    restore it, if records/ no longer describes {paths.store_path(store_id, root=root)}:\n"
            f"      pixi run release {store_id} --resolve-snapshot restore\n"
            f"    or delete it, if records/ still describes that Store:\n"
            f"      pixi run release {store_id} --resolve-snapshot delete"
        )
    raise ForceSnapshotPendingError(
        "Refusing to run: a forced run of these releases stopped before it began to "
        "publish, and left the snapshot of the records it was replacing (#195):\n"
        + "\n".join(lines)
        + "\nNothing was written. Either resolution also clears Snakemake's marks that the "
        "killed run's outputs are incomplete. If Snakemake then reports the working directory "
        "locked, check that no other run is active and run "
        "`snakemake --snakefile workflow/Snakefile --unlock`."
    )


# The workflow's rules that write a phase's register record (ADR 0037).
_REGISTER_RULES: dict[str, str] = {"register": BUILD_PHASE, "completion_register": COMPLETION_PHASE}


def job_record(rule: str, step: str | None) -> str | None:
    """The record a workflow job writes: its step's, its phase's register's, or None.

    `build_manifest`, `column_map` and `sparse_regions` write no record. The preflight
    tells a completion-phase job from a build-phase one by this name (#305).
    """
    if step is not None:
        return step
    phase = _REGISTER_RULES.get(rule)
    return REGISTER_STEPS[phase] if phase is not None else None


def completing_own_stores(
    jobs: Iterable[tuple[Path | str, str, str | None]],
    *,
    registry_root: Path | str,
) -> frozenset[str]:
    """The releases whose every scheduled job completes their own published Observed-Only Store (#305).

    `jobs` is the (artifact root, store_id, record) of every job the run is
    about to execute, `record` as `job_record` names it. Completing that Store
    is a release's next step, not a rebuild of it (ADR 0037). Whether it is
    published and not yet completed is read from records, never from the Store
    (ADR 0023): the build phase's `records/register.json` exists and the
    completion phase's does not. Which records belong to the completion phase
    is the plan's to say, so a two-id child's `complete` stays a build of its
    Store.
    """
    scheduled: dict[tuple[Path, str], set[str | None]] = {}
    for root, store_id, record in jobs:
        if paths.is_valid_store_id(store_id):
            scheduled.setdefault((Path(root), store_id), set()).add(record)
    completing: set[str] = set()
    for (root, store_id), records in scheduled.items():
        registers = {
            phase: paths.record_path(store_id, name, root=root) for phase, name in REGISTER_STEPS.items()
        }
        if not registers[BUILD_PHASE].is_file() or _lstat_exists(registers[COMPLETION_PHASE]):
            continue
        loaded = load_bundle(store_id, registry_root=registry_root)
        if not loaded.completes_own_store:
            continue
        completion = {step.name for step in plan(loaded, artifact_root=root) if step.phase == COMPLETION_PHASE}
        completion.add(REGISTER_STEPS[COMPLETION_PHASE])
        if records <= completion:
            completing.add(store_id)
    return frozenset(completing)


def refuse_rebuilding_published_releases(
    scheduled: Iterable[tuple[Path | str, str]],
    forced: Iterable[str] = frozenset(),
    completing: Iterable[str] = frozenset(),
) -> None:
    """Refuse a workflow run that would execute a job for a published release (#195).

    `scheduled` is the (artifact root, store_id) of every job the run is about
    to execute. The workflow calls this before its first job starts, because
    Snakemake deletes a job's existing outputs before running it: a check made
    inside the job would already have cost the release its records. An
    up-to-date release schedules no job, so it never reaches this check.

    A release in `forced` (`forced_releases`) is let through to be replaced,
    and so is one in `completing` (`completing_own_stores`), whose jobs only
    complete the Observed-Only Store it published (#305). Every other
    published release is refused.
    """
    passed = frozenset(forced) | frozenset(completing)
    published = [
        (store_id, str(paths.store_path(store_id, root=root)))
        for root, store_id in _scheduled_releases(scheduled)
        if store_id not in passed and _lstat_exists(paths.store_path(store_id, root=root))
    ]
    if published:
        listed = "\n".join(f"  {store_id}: {store_p}" for store_id, store_p in published)
        raise StoreExistsError(
            "Refusing to run: these releases are already published, and this run would "
            f"rebuild them, rewriting their work/ and records/:\n{listed}\n"
            "Nothing was written. To replace one, name its id as a target and add "
            "`--config force=1`; the replaced Store, its records and its validation.yaml "
            "are archived under replaced/<UTC>/ beside it (#195)."
        )


def refuse_unevidenced_outputs(
    scheduled: Iterable[tuple[Path | str, str]],
    forced: Iterable[str] = frozenset(),
    registry_root: Path | str | None = None,
    rerun: Iterable[tuple[Path | str, str, str | None]] = (),
) -> None:
    """Refuse a run that would reuse a staged gated completion that is not still the evidenced one (#627).

    A record that succeeded is up to date as far as Snakemake can tell, so a
    staged Store a gated completion's sequence left would be read by every
    later step and published. It is held to the evidence of each stage that
    has succeeded (`release_identity.require_sequence_evidence`), whatever
    any register record says. A release with nothing staged has nothing to
    reuse; a forced release rebuilds it under the start gate. Nothing is
    deleted.

    A direct `snakemake` run checks the same before its first job (the
    Snakefile's `onstart`), passing the records its jobs will write again as
    `rerun` (`(root, store_id, record)`, as `job_record` names them): a step
    that runs again is not reused, so neither it nor what follows it is
    held to its old record. A gated producer the run would make again over
    the staged Store it made, once its start record is gone, is refused
    first (`release_identity.require_producer_receipt_kept`): Snakemake would
    remove its record, the only receipt left.
    """
    passed = frozenset(forced)
    again = {(str(Path(root)), store_id, record) for root, store_id, record in rerun}
    for root, store_id in _scheduled_releases(scheduled):
        staged = paths.partial_store_path(store_id, root=root)
        if store_id in passed or not staged.is_dir():
            continue
        loaded = load_bundle(store_id, registry_root=registry_root)
        steps = plan(loaded, artifact_root=root)
        rewritten = {step.name for step in steps if (str(Path(root)), store_id, step.name) in again}
        records = {
            step.name: None if step.name in rewritten
            else read_record(paths.record_path(store_id, step.name, root=root))
            for step in steps
        }
        # Before the records the run rewrites are dropped: a producer scheduled again must not
        # take with it the only receipt of what made the staged Store (#627 review).
        on_disk = {name: load_record(store_id, name, root=root) for name in rewritten}
        start_left = _lstat_exists(paths.completion_start_path(store_id, root=root))
        for phase in dict.fromkeys(step.phase for step in steps):
            phase_steps = [step for step in steps if step.phase == phase]
            release_identity.require_producer_receipt_kept(
                phase_steps, on_disk, rewritten, staged, start_left=start_left)
            release_identity.require_bound_not_imputed(loaded, phase_steps, records, staged)
            release_identity.require_sequence_evidence(phase_steps, records, staged)


def _schedule_digest(release_run: str, root: Path | str, store_id: str, records: Iterable[str | None]) -> str:
    """One release's scheduled records under run `release_run`, as `preflighted_schedule` hands them off (#627)."""
    jobs = sorted({record or "" for record in records})
    return hashlib.sha256(json.dumps([str(release_run), str(Path(root)), store_id, jobs]).encode("utf-8")).hexdigest()


def _records_by_release(rerun: Iterable[tuple[Path | str, str, str | None]]) -> dict[tuple[Path, str], list[str | None]]:
    by_release: dict[tuple[Path, str], list[str | None]] = {}
    for root, store_id, record in rerun:
        by_release.setdefault((Path(root), store_id), []).append(record)
    return by_release


def preflighted_schedule(release_run: str, rerun: Iterable[tuple[Path | str, str, str | None]]) -> str | None:
    """The `PREFLIGHTED_SCHEDULE_ENV` value: what the preflight of run `release_run` checked, release by release (#627).

    `rerun` is what `prepare_release_run` was given, `(root, store_id,
    record)` as `job_record` names them. Each scheduled release gives one
    digest of its own records under this run, so `onstart` spares exactly
    the releases whose jobs are those the preflight checked. None, and so no
    hand-off and every release checked again, when the value would pass
    `PREFLIGHTED_SCHEDULE_MAX`.
    """
    value = ",".join(sorted(
        _schedule_digest(release_run, root, store_id, records)
        for (root, store_id), records in _records_by_release(rerun).items()
    ))
    return value if len(value) <= PREFLIGHTED_SCHEDULE_MAX else None


def refuse_unevidenced_schedule(
    scheduled: Iterable[tuple[Path | str, str]],
    rerun: Iterable[tuple[Path | str, str, str | None]],
    *,
    release_run: str | None,
    handoff: str | None,
    registry_root: Path | str | None = None,
) -> list[str]:
    """The Snakefile's `onstart` check of the staged gated completions its jobs would reuse (#627).

    Snakemake plans the run again when it starts, so the schedule it runs
    can differ from the dry run the entry point's preflight checked: an LD
    Store touched in between schedules Clumps again over a Store it has
    already clumped. `refuse_unevidenced_outputs` runs on each release whose
    jobs in the schedule the run actually has (`scheduled`, `rerun`) are not
    those `handoff` (`PREFLIGHTED_SCHEDULE_ENV`) shows the preflight of
    this same run (`release_run`) checked, with the records it will write
    again, as the preflight ran it; a release whose jobs are unchanged is not
    read again, whatever another's jobs did. A release the run forces is
    exempt, as in the preflight, when it holds the run's snapshot
    (`forced_by_transaction`). A direct run, which has no `release_run`, and
    a run with no hand-off check every release. Returns the ids of the
    releases it checked; nothing is deleted.
    """
    by_release = _records_by_release(rerun)
    spared = set(handoff.split(",")) if release_run and handoff else set()
    changed = [
        (root, store_id) for root, store_id in _scheduled_releases(scheduled)
        if not release_run
        or _schedule_digest(release_run, root, store_id, by_release.get((root, store_id), [])) not in spared
    ]
    if not changed:
        return []
    refuse_unevidenced_outputs(
        changed, forced=forced_by_transaction(release_run, changed), registry_root=registry_root,
        rerun=[(root, store_id, record) for (root, store_id) in changed for record in by_release.get((root, store_id), [])],
    )
    return [store_id for _, store_id in changed]


def prepare_release_run(
    scheduled: Iterable[tuple[Path | str, str]],
    *,
    forced: Iterable[str] = frozenset(),
    stamp: str | None = None,
    completing: Iterable[str] = frozenset(),
    registry_root: Path | str | None = None,
    rerun: Iterable[tuple[Path | str, str, str | None]] = (),
) -> list[Path]:
    """The entry point's preflight: refuse, then snapshot what a forced run may replace (#195).

    The entry point (`ogstores.release`) calls this after it has completed any
    pending publication and before Snakemake starts. It refuses a scheduled
    release that still has a pending publication or a leftover snapshot, and
    an unforced published release unless it is `completing` its own
    Observed-Only Store (#305), so a refused run takes no snapshot. It also
    removes the hidden partial copy an interrupted snapshot can leave. Then, for
    each forced release whose Store is published, it copies `records/` to
    `records.before-force-<stamp>/`, keeping mtimes so a restored record is the
    one Snakemake saw. It returns the snapshots for the entry point to settle
    when the run ends. `rerun` is the records the run's jobs will write again,
    as its dry run scheduled them (`release.scheduled_records`): as in the
    Snakefile's `onstart`, a staged gated completion is held to the last
    stage it keeps, not to a record about to be rewritten (#627).
    """
    releases = _scheduled_releases(scheduled)
    forced_ids = frozenset(forced)
    pending = [
        str(paths.publication_marker(store_id, root=root))
        for root, store_id in releases
        if _lstat_exists(paths.publication_marker(store_id, root=root))
    ]
    if pending:
        raise PublicationPendingError(
            "Refusing to run: these publications have not finished: " + ", ".join(pending)
            + ". An interrupted corrected rebuild's waits for `pixi run release <id> --recover-publication`"
            " (ADR 0045, amendment of 17 Dec 2026)."
        )
    refuse_pending_force_snapshots(releases)
    refuse_rebuilding_published_releases(releases, forced=forced_ids, completing=completing)
    refuse_unevidenced_outputs(releases, forced=forced_ids, registry_root=registry_root, rerun=rerun)
    for root, store_id in releases:
        store_dir_p = paths.store_dir(store_id, root=root)
        if store_dir_p.is_dir():
            for stale in store_dir_p.glob(f".{paths.FORCE_SNAPSHOT_PREFIX}*.copying"):
                shutil.rmtree(stale)
        # A forced run rebuilds the Store an interrupted completion was reading,
        # so it discards that completion's checkpoint, and the record of its
        # start, rather than resume it. Nothing else discards one (#305).
        checkpoint = paths.completion_checkpoint_path(store_id, root=root)
        if store_id in forced_ids and _lstat_exists(checkpoint):
            shutil.rmtree(checkpoint)
        if store_id in forced_ids:
            _remove_path_if_exists(paths.completion_start_path(store_id, root=root))

    run_stamp = stamp or utc_stamp()
    snapshots: list[Path] = []
    for root, store_id in releases:
        if store_id not in forced_ids or not _lstat_exists(paths.store_path(store_id, root=root)):
            continue
        snapshots.append(snapshot_records(store_id, root, run_stamp))
    return snapshots


def snapshot_records(store_id: str, root: Path | str, stamp: str) -> Path:
    """Copy `records/` to `records.before-force-<stamp>/`, keeping mtimes, and return it (#195).

    Copied under a hidden name, then renamed, so a half-copied snapshot is
    never mistaken for a complete one. Only the copy: `prepare_release_run`
    also refuses and discards what a forced rebuild replaces, and
    `ogstores.publish_rewrite` takes the snapshot alone (#533).
    """
    snapshot = paths.force_snapshot_path(store_id, stamp, root=root)
    staging = snapshot.with_name(f".{snapshot.name}.copying")
    records = paths.records_dir(store_id, root=root)
    try:
        if records.is_dir():
            shutil.copytree(records, staging, symlinks=True)
        else:
            staging.mkdir(parents=True)
    except BaseException:
        # A half copy is no snapshot: remove it, so nothing is left to resolve.
        shutil.rmtree(staging, ignore_errors=True)
        raise
    staging.rename(snapshot)
    fsync_dir(snapshot.parent)
    return snapshot


def archive_force_snapshot(snapshot: Path, archive_dir: Path | None = None) -> Path:
    """Move a forced run's records snapshot into its release's archive, as `records/` (#195)."""
    stamp = snapshot.name[len(paths.FORCE_SNAPSHOT_PREFIX):]
    archive = archive_dir or snapshot.parent / paths.REPLACED_DIRNAME / stamp
    destination = archive / "records"
    if _lstat_exists(destination):
        raise FileExistsError(f"Cannot archive {snapshot}: {destination} already exists")
    archive.mkdir(parents=True, exist_ok=True)
    snapshot.rename(destination)
    fsync_dir(archive)
    fsync_dir(snapshot.parent)
    return destination


def restore_force_snapshot(snapshot: Path) -> Path:
    """Put a forced run's snapshot back as `records/`, discarding the failed run's records (#195)."""
    records = snapshot.parent / "records"
    stamp = snapshot.name[len(paths.FORCE_SNAPSHOT_PREFIX):]
    aside = snapshot.parent / f".records.failed-force-{stamp}"
    if _lstat_exists(records):
        records.rename(aside)
    snapshot.rename(records)
    fsync_dir(snapshot.parent)
    if _lstat_exists(aside):
        shutil.rmtree(aside)
    return records


def settle_force_snapshots(snapshots: Iterable[Path], *, succeeded: bool) -> None:
    """Resolve a finished run's records snapshots (#195).

    A snapshot a completed publication already archived is gone and skipped.
    A release whose publication is still pending is refused here: only
    `register.complete_publication` may finish it, and the entry point calls it
    first. Otherwise, after success the snapshot joins `replaced/<stamp>/`; after
    a failure it is restored, so `records/` again describes the Store beside it.
    """
    for snapshot in snapshots:
        if not _lstat_exists(snapshot):
            continue
        marker = snapshot.parent / paths.PUBLICATION_MARKER
        if _lstat_exists(marker):
            raise PublicationPendingError(
                f"{snapshot} belongs to the pending publication {marker}; complete it first"
            )
        if succeeded:
            archive_force_snapshot(snapshot)
        else:
            restore_force_snapshot(snapshot)


_STAMP_PATTERN: re.Pattern[str] = re.compile(r"\A\d{8}T\d{6}Z\Z")


def forced_by_transaction(
    token: str | None, scheduled: Iterable[tuple[Path | str, str]]
) -> frozenset[str]:
    """The releases this entry-point run may replace: those holding its snapshot (#195).

    The entry point passes its run's stamp to Snakemake as `release_run`.
    A release is forced only when it holds `records.before-force-<that stamp>/`,
    which only the entry point creates, so a hand-written `--config` reaches
    nothing by accident.
    """
    if not token:
        return frozenset()
    if not _STAMP_PATTERN.match(str(token)):
        raise ValueError(f"release_run={token!r} is not a run stamp (YYYYMMDDTHHMMSSZ)")
    return frozenset(
        store_id
        for root, store_id in _scheduled_releases(scheduled)
        if paths.force_snapshot_path(store_id, str(token), root=root).is_dir()
    )


def _read_exec_status(fd: int) -> str:
    """Read the supervisor's one-shot exec-status pipe to EOF.

    Empty means the command was executed (the supervisor closes the pipe
    without writing). A decimal errno means `subprocess.Popen` failed inside
    the supervisor; the caller turns it back into the exception type the old
    direct `Popen` would have raised.
    """
    chunks: list[bytes] = []
    while True:
        try:
            chunk = os.read(fd, 64)
        except OSError:
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks).decode("ascii", "replace").strip()


def _supervised_command(
    executed_argv: list[str],
    liveness_fd: int,
    exec_status_fd: int,
) -> list[str]:
    """Return the argv that runs `executed_argv` under the isolated-group supervisor.

    The supervisor is started with `start_new_session=True`, so it leads the
    session/group, and it holds the read end of the parent-liveness pipe. If this
    process dies abruptly, the write end closes and the supervisor SIGKILLs the
    detached build group instead of leaving it running. It also holds the write
    end of a one-shot exec-status pipe, so a failed exec is reported back with
    its errno. See `ogstores._pdeath_supervisor`.
    """
    return [
        sys.executable,
        "-c",
        _SUPERVISOR_BOOTSTRAP,
        str(liveness_fd),
        str(exec_status_fd),
        *executed_argv,
    ]


def _finish_build_phase_publication(step: Step, store_id: str, root: Path, release_run: str | None) -> None:
    """Finish the build phase's publication before a step that reads it stages anything (ADR 0037).

    A step with a `published_store_arg` reads the published Store its
    release's build phase has just published; that publication is finished
    before anything is staged beside it. `register` imports this module,
    hence the import here.
    """
    if step.published_store_arg is not None:
        from ogstores import register

        staged_registry = None
        if paths.serving_paths_configured():
            root, staged_registry = paths.staged_roots(root, os.environ.get(STAGED_REGISTRY_ROOT_ENV))
        register.finish_build_phase_publication(
            store_id, root, staged_registry=staged_registry, release_run=release_run)


def _record_completion_start(
    step: Step, executed_argv: list[str], store_id: str, root: Path, engine_commit: str,
    inputs: list[dict[str, Any]] | None = None,
) -> None:
    """Record the plan, engine and inputs a fresh `complete-dense` or `complete-hybrid` starts from, before it can checkpoint.

    An interrupted completion is then resumed only from that plan, by the
    engine that started it (#305), on the input content it could read at the
    start (#627, `release_identity.require_same_inputs`). A gated start has
    just read every input strictly, so passes that reading (`inputs`) rather
    than reading the parent Store and references again. A resumed
    completion, and any other step, records nothing.
    """
    if step.name == "complete" and executed_argv[1:2] in ([COMPLETE_DENSE], [COMPLETE_HYBRID]):
        write_record_atomically(
            {
                "planned_argv": list(step.argv),
                "checkpoint": str(paths.completion_checkpoint_path(store_id, root=root)),
                "opengwasdb_rev": engine_commit,
                "inputs": inputs if inputs is not None else release_identity.input_evidence(step.inputs, strict=False),
            },
            paths.completion_start_path(store_id, root=root),
        )


def _record_verified_completion(store_id: str, root: Path, verified: Mapping[str, Any]) -> None:
    """Add a gated completion's verified receipt to its start record, durably, before its success record (#627).

    `verified` is written only once the step's own checks have passed after
    its engine exited 0: the inputs read again as they were at the start,
    and the output digested (`release_identity.producer_evidence`), whose
    receipt it holds as `evidence`, beside the exit (`checkpoint_removed`
    says whether the engine removed its checkpoint). An exit whose checks
    were rejected, or stopped before they finished, gets no receipt, and the
    retry does not reuse its output (`_retry_after_engine_exit`). The start
    record, and with it the receipt, outlives the step's success record
    until the next gated step, which Snakemake starts only once it has
    recorded this one: a failed job's output is removed by Snakemake, and
    the receipt is what is left. An `exited` entry an earlier version wrote
    after the exit alone is dropped here, and never authorises reuse.
    """
    start = paths.completion_start_path(store_id, root=root)
    started = _started_completion(store_id, root)
    if started:
        started.pop("exited", None)
        write_record_atomically({**started, "verified": dict(verified)}, start)


def _set_aside(path: Path, stamp: str) -> None:
    """Rename `path` aside as `<name>.set-aside-<stamp>`, kept; `-2`, `-3`... when a retry in the same second took that name (#627).

    Nothing is renamed over: a name already taken is skipped, never replaced.
    """
    aside = path.with_name(f"{path.name}.set-aside-{stamp}")
    n = 1
    while _lstat_exists(aside):
        n += 1
        aside = path.with_name(f"{path.name}.set-aside-{stamp}-{n}")
    path.rename(aside)


def _finished(started: Mapping[str, Any]) -> bool:
    """Whether a start record's verified receipt says plainly that its engine exited 0, its checkpoint gone, and its checks passed (#627)."""
    verified = started.get("verified")
    return (
        isinstance(verified, Mapping) and verified.get("exit_code") == 0 and verified.get("checkpoint_removed") is True
        and verified.get("opengwasdb_rev") == started.get("opengwasdb_rev") and isinstance(verified.get("argv"), list)
        and isinstance(verified.get("evidence"), Mapping)
    )


def _retry_after_engine_exit(
    step: Step, store_id: str, root: Path, current: str, inputs: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Decide a gated completion's retry over a staged Store it left with no checkpoint and no record (#627).

    Its engine has gone past its checkpoint, so nothing is left to resume and
    a fresh start would meet its destination. Only the start record
    (`_record_completion_start`) says what made the staged Store, and the
    retry must match it: the plan's argv, the engine now installed (one the
    review receipt names for the rule), and `inputs`, the content just read.
    Then:

    - With no verified receipt (`_record_verified_completion`), the output
      is not evidenced, whatever the engine's exit was: its checks were
      rejected or never finished, or an earlier version recorded the exit
      alone (`exited`). It is set aside beside it, kept, and None is
      returned for a fresh start from the same plan, so under the same
      `--release-id`.
    - With one, the receipt must say the engine exited 0 having removed its
      checkpoint, name the engine that started it, and bind the checks the
      retry repeats: the rule, engine, plan, argv and the inputs just read
      (no second read). The staged Store is then digested, and must be the
      output the receipt verified. The receipt, with that evidence, is
      returned, and the caller records it without running the engine again.

    Anything else refuses, with the staged Store, the start record and every
    record kept: nothing is deleted or overwritten.
    """
    partial = paths.partial_store_path(store_id, root=root)
    use = f"retry {store_id}'s completion over the staged Store {partial} it left"

    def refuse(why: str) -> ResumeRefusedError:
        return ResumeRefusedError(
            f"Step {step.name!r} for {store_id} finds the staged Store {partial} with no checkpoint and no record "
            f"of its step: {why}. Nothing was run, moved or deleted; the staged Store is kept for its operator, "
            "who may move it aside to start the completion again."
        )

    started = _require_started_as_now(step, store_id, root, current, inputs, use=use, refuse=refuse)
    if "verified" not in started:
        _assert_real_directory(partial, "partial store")
        _set_aside(partial, utc_stamp())
        fsync_dir(partial.parent)
        return None
    started_by = started.get("opengwasdb_rev")
    verified = started["verified"]
    if not _finished(started):
        raise refuse(f"its start record's verified receipt does not say plainly that its engine finished and its "
                     f"checks passed: {verified!r}")
    recorded = verified["evidence"]
    try:
        now = release_identity.producer_evidence(step, verified["argv"], str(started_by), inputs, partial, reread=False)
    except release_identity.ReleaseIdentityError as exc:
        raise refuse(f"its output cannot be digested against its verified receipt ({exc})") from exc
    if set(recorded) != set(now) or any(recorded[key] != now[key] for key in now if key != "output"):
        raise refuse("its verified receipt does not bind the rule, engine, plan, argv and inputs this retry checks")
    if recorded["output"] != now["output"]:
        raise refuse(f"it is not the output its receipt verified: it reads {now['output']!r}, the receipt "
                     f"names {recorded['output']!r}")
    return {**verified, "evidence": now}


def _require_started_as_now(
    step: Step, store_id: str, root: Path, current: str, inputs: list[dict[str, Any]], *,
    use: str, refuse: Any,
) -> dict[str, Any]:
    """The start record of the gated completion a retry meets, when it started as the retry would now (#627).

    It must exist and hold the plan's argv, the engine installed now (one
    the review receipt names for the rule), and `inputs`, the content the
    retry has just read. Otherwise `refuse(why)` is raised, before anything
    is moved.
    """
    started = _started_completion(store_id, root)
    if not started:
        raise refuse("this workflow has no record of starting the completion that made it "
                     f"({paths.completion_start_path(store_id, root=root)})")
    if started.get("planned_argv") != list(step.argv):
        planned = started.get("planned_argv")
        change = argv_change(planned, list(step.argv)) if isinstance(planned, list) else "no plan recorded"
        raise refuse(f"it was started from another plan: {change}")
    started_by = started.get("opengwasdb_rev")
    if started_by != current:
        raise refuse(f"opengwasdb {started_by} started it, not opengwasdb {current}, the engine installed")
    try:
        release_identity.require_reviewed_producer(step.evidence_rule, str(started_by), use=use)
        release_identity.require_same_inputs(started, step.inputs, use=use, now=inputs)
    except release_identity.ReleaseIdentityError as exc:
        raise refuse(str(exc)) from exc
    return started


def _retry_over_committed_destination(
    step: Step, store_id: str, root: Path, current: str, inputs: list[dict[str, Any]],
) -> None:
    """Clear the way for a gated completion stopped between committing its destination and removing its checkpoint (#627).

    The engine renames its destination into place, then removes its
    checkpoint recursively, so a stop between the two leaves both, the
    checkpoint whole or in part: a resume's staging would refuse the
    destination, and a fresh start the checkpoint. Nothing stores reads says
    whether what is left of the checkpoint is intact; its engine owns that
    (ADR 0023), and refuses one its removal has reached in part, which a
    resume would meet on every retry. The retry must match the start record
    first (`_require_started_as_now`); otherwise it refuses with both kept in
    place. Then the checkpoint and the destination, whose bytes nothing has
    evidenced, are both set aside beside them, kept, the checkpoint first,
    and the completion starts again from the same plan, so under the same
    `--release-id`. A
    checkpoint with no destination beside it is an ordinary interruption,
    resumed by `resume_argv_for_completion`. Nothing is deleted or
    overwritten.
    """
    partial = paths.partial_store_path(store_id, root=root)
    checkpoint = paths.completion_checkpoint_path(store_id, root=root)

    def refuse(why: str) -> ResumeRefusedError:
        return ResumeRefusedError(
            f"Step {step.name!r} for {store_id} finds the staged Store {partial} beside the checkpoint "
            f"{checkpoint}: its engine wrote its destination and stopped before removing the checkpoint, "
            f"but {why}. Nothing was run, moved or deleted; both are kept for its operator."
        )

    _require_started_as_now(step, store_id, root, current, inputs,
                            use=f"retry {store_id}'s completion over {partial} and {checkpoint}", refuse=refuse)
    _assert_real_directory(partial, "partial store")
    _assert_real_directory(checkpoint, "completion checkpoint")
    stamp = utc_stamp()
    # The checkpoint goes first, durably: a stop before the staged Store follows leaves that
    # Store alone, an output with no receipt, which the next retry sets aside and starts again
    # (`_retry_after_engine_exit`). The other order would leave the checkpoint for a resume.
    _set_aside(checkpoint, stamp)
    fsync_dir(checkpoint.parent)
    _set_aside(partial, stamp)
    fsync_dir(partial.parent)


def _require_unfinished_attempt_as_now(
    step: Step, store_id: str, root: Path, current: str, inputs: list[dict[str, Any]],
) -> None:
    """Hold a gated completion that finds no checkpoint to its start record, if its attempt is unfinished (#627 review).

    The start record of an unfinished attempt is the evidence of what that
    attempt is, however much of its work is left: a run stopped before its
    engine launched, or a retry stopped once it had set its staged Store, or
    that and its checkpoint, aside, leaves the record and neither path. The
    retry must then match it (`_require_started_as_now`) before the fresh
    start replaces it, so the release id it pins is never claimed by other
    inputs, plan or engine. A mismatch refuses with the record and every
    set-aside copy kept. An attempt whose receipt says plainly that it
    finished (`_finished`) is over: no retry sets its verified output aside,
    so with none left its operator moved it, and the start is fresh, as it
    is with no start record. A record that cannot be read refuses.
    """
    start = paths.completion_start_path(store_id, root=root)
    if not _lstat_exists(start) or _finished(_started_completion(store_id, root)):
        return

    def refuse(why: str) -> ResumeRefusedError:
        return ResumeRefusedError(
            f"Step {step.name!r} for {store_id} finds the start record {start} of a completion that has not "
            f"finished, and no staged Store or checkpoint left of it, but {why}. Nothing was run, moved or "
            "deleted; the start record is kept. Put back what it records to continue that attempt under its "
            "release id. To start afresh deliberately, its operator moves the start record aside, kept."
        )

    _require_started_as_now(step, store_id, root, current, inputs,
                            use=f"start {store_id}'s completion over the start record {start}", refuse=refuse)


TEMP_VARIABLES = ("TMPDIR", "TMP", "TEMP")


def step_env(
    env: Mapping[str, str] | None, store_id: str, root: Path | str, *, scratch: Path | None = None,
) -> dict[str, str]:
    """The environment every step's subprocess runs in: `env` (or ours), with temp files on the artifact root.

    `opengwasdb` spills through `tempfile`, which follows `TMPDIR`, and `/tmp`
    is on a small root filesystem (#312). This is the one place a step's
    environment is built, so no step can miss it. The directory is the
    step's to use and is not removed here.
    """
    tmp = paths.tmp_dir(store_id, root=root) if scratch is None else scratch
    tmp.mkdir(parents=True, exist_ok=True)
    return {**(os.environ if env is None else env), **dict.fromkeys(TEMP_VARIABLES, str(tmp))}


def execute_step(
    step: Step,
    store_id: str | None = None,
    *,
    bundle: Bundle | None = None,
    artifact_root: Path | str | None = None,
    force: bool = False,
    check: bool = True,
    resume: bool = False,
    publish: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    timeout: float | None = None,
    required_engine: engine.EngineIdentity | None = None,
    lock_fds: tuple[int, ...] = (),
    release_run: str | None = None,
    increment_resume: bool = False,
    increment_start: tuple[Path, Mapping[str, Any]] | None = None,
    continue_build: bool = False,
) -> StepResult:
    """Execute one Step in a staged release transaction and record it atomically.

    Parameters:
        step: The Step to execute (holding name, argv, inputs, outputs).
        store_id: Target store release ID (e.g. 'OGS-00042'). Required if bundle is omitted.
        bundle: Optional Bundle to derive store_id and artifact_root if not explicitly supplied.
        artifact_root: Optional artifact directory override.
        force: If True, permit replacing an existing final Store during terminal publication.
        check: If True, raise StepExecutionError on nonzero exit or command failure.
        resume: If True, preserve existing .partial staging directory across executions.
        publish: If True, atomically publish .partial -> final Store upon successful 'validate' step.
        env: Optional environment variables for the subprocess.
        cwd: Optional working directory for the subprocess.
        timeout: Optional execution timeout in seconds.
        required_engine: Verified Increment executable and commit, when the route has pinned it.
        lock_fds: Private release locks the supervisor retains through process-group teardown.
        release_run: The entry point's run stamp (Snakemake's `release_run`), under which the
            build phase's own pending publication, a corrected rebuild's included, is finished here.
        increment_resume: An Increment build or completion runs the engine's resume of the
            checkpoint beside its destination (`increment_resume_argv`), not its planned argv.
            `increment_execution` decides it from the start record (#647).
        increment_start: `(path, record)`: the start record a fresh Increment build,
            completion or splice writes before its engine launches (#647).
        continue_build: A Store's `build-hybrid` continues from the checkpoint beside its staged
            Store (`continued_build_argv`). `recomplete` decides it, once its attempt's record
            holds the plan and the engine to the ones that started it.
    """
    if store_id is None:
        if bundle is not None:
            store_id = bundle.store_id
        else:
            raise ValueError("execute_step requires either store_id or bundle")

    paths.require_valid_store_id(store_id)

    # The artifact root is deployment configuration, never a Build Recipe fact
    # (issue #126). Callers normally pass the root resolved by
    # `paths.artifact_root()`; without one, resolve it here.
    resolved_root = (
        Path(artifact_root) if artifact_root is not None else paths.artifact_root()
    )

    # 1. Validate step.name security and write preflight record if invalid
    try:
        validate_step_name(step.name)
    except ValueError as val_err:
        if paths.is_valid_store_id(store_id):
            record_p = paths.record_path(store_id, "unknown", root=resolved_root)
            err_res = StepResult(
                step=str(step.name),
                store_id=store_id,
                exit_code=1,
                success=False,
                start_time=utc_timestamp(),
                end_time=utc_timestamp(),
                elapsed_seconds=0.0,
                argv=list(step.argv),
                planned_argv=list(step.argv),
                inputs=[str(p) for p in step.inputs],
                outputs=[str(p) for p in step.outputs],
                opengwasdb_rev=UNAVAILABLE,
                opengwasdb_version=UNAVAILABLE,
                opengwasdb_executable=UNAVAILABLE,
                stdout="",
                stderr=str(val_err),
                record_path=str(record_p),
                published_store=None,
            )
            write_record_atomically(err_res.to_dict(), record_p)
        raise val_err

    increment = _INCREMENT_NAME.fullmatch(step.name)
    increment_outputs: list[Path] | None = None
    increment_tmp: Path | None = None
    if increment:
        if force or resume or publish:
            raise ValueError(f"{step.name}: Increment steps only execute into staging")
        resolved_root = resolved_root.resolve()
        record = paths.record_path(store_id, step.name, root=resolved_root)
        increment_tmp = paths.tmp_dir(store_id, root=resolved_root) / "increments" / increment.group(1)
        for writable in (record, increment_tmp):
            paths.require_unlinked_stage_path(writable, resolved_root)
            paths.require_stage_write_path(writable, resolved_root)
        paths.require_local_stage_links(increment_tmp, resolved_root, writable=True)
        if increment_resume and increment.group(2) not in ("build", "complete"):
            raise ValueError(f"{step.name}: only an Increment's build or completion resumes")
        if increment_start is not None and increment.group(2) not in ("build", "complete", "splice"):
            raise ValueError(f"{step.name}: only an Increment's build, completion or splice records its start")
        if increment_resume and increment_start is not None:
            raise ValueError(f"{step.name}: a resumed Increment step keeps the start record it resumes")
        increment_outputs = _increment_output_paths(
            step, store_id, resolved_root, *increment.groups(), resuming=increment_resume,
        )
        if increment_start is not None:
            paths.require_unlinked_stage_path(increment_start[0], resolved_root)
            paths.require_stage_write_path(increment_start[0], resolved_root)
        if required_engine is None:
            raise ValueError(f"{step.name}: the Increment requires a verified engine")
        for output in increment_outputs:
            output.parent.mkdir(parents=True, exist_ok=True)

    # 2. Publication gating: reject publish=True on non-validate steps
    if publish and step.name != "validate":
        err_msg = (
            f"Premature publication rejected: publish=True is permitted only on terminal "
            f"'validate' step, not on step {step.name!r}."
        )
        record_p = paths.record_path(store_id, step.name, root=resolved_root)
        err_res = StepResult(
            step=step.name,
            store_id=store_id,
            exit_code=1,
            success=False,
            start_time=utc_timestamp(),
            end_time=utc_timestamp(),
            elapsed_seconds=0.0,
            argv=list(step.argv),
            planned_argv=list(step.argv),
            inputs=[str(p) for p in step.inputs],
            outputs=[str(p) for p in step.outputs],
            opengwasdb_rev=UNAVAILABLE,
            opengwasdb_version=UNAVAILABLE,
            opengwasdb_executable=UNAVAILABLE,
            stdout="",
            stderr=err_msg,
            record_path=str(record_p),
            published_store=None,
        )
        write_record_atomically(err_res.to_dict(), record_p)
        raise ValueError(err_msg)

    target_store_p = paths.store_path(store_id, root=resolved_root)
    partial_store_p = paths.partial_store_path(store_id, root=resolved_root)
    backup_store_p = paths.store_dir(store_id, root=resolved_root) / "store.opengwasdb.backup"
    record_p = paths.record_path(store_id, step.name, root=resolved_root)
    is_producing = is_store_producing_step(step)
    is_variant_reference = step.name == VARIANT_REFERENCE_STEP
    ref_target_p = step.outputs[0] if (is_variant_reference and step.outputs) else None

    # 3. Preflight paths and recover any stale backup from prior crash/interruption
    if not increment:
        _preflight_paths(store_id, resolved_root)
        _finish_build_phase_publication(step, store_id, resolved_root, release_run)
        _recover_pending_backup(store_id, resolved_root)

    # A gated completion's sequence (`release_identity.bind_evidence`, #627) is
    # refused before anything is cleaned up unless it can be evidenced: the
    # producer starts only under an engine reviewed for its rule, on inputs
    # whose content is read now; a later step reads the content it receives
    # and its own inputs beside it.
    rule = step.evidence_rule if not increment else None
    started_inputs: list[dict[str, Any]] | None = None
    received: dict[str, str] | None = None
    finished: dict[str, Any] | None = None
    if rule is not None and is_producing:
        starter = required_engine.executable if required_engine is not None else step.argv[0]
        starting = get_opengwasdb_revision(executable=get_opengwasdb_executable(starter, env=env), env=env)
        release_identity.require_reviewed_producer(rule, starting, use=f"start {store_id}'s {step.argv[1]}")
        started_inputs = release_identity.input_evidence(step.inputs)
        # Its engine may have finished, and removed its checkpoint, before this process recorded it.
        checkpoint_p = paths.completion_checkpoint_path(store_id, root=resolved_root)
        if resume and step.name == "complete" and _lstat_exists(partial_store_p) and not _lstat_exists(checkpoint_p):
            finished = _retry_after_engine_exit(step, store_id, resolved_root, starting, started_inputs)
        # Or stopped between committing its destination and removing its checkpoint.
        elif step.name == "complete" and _lstat_exists(partial_store_p) and _lstat_exists(checkpoint_p):
            _retry_over_committed_destination(step, store_id, resolved_root, starting, started_inputs)
        # Or left neither (stopped before its engine launched, or once a retry set both aside): its
        # start record still holds it, before anything replaces that record. A checkpoint alone
        # is held to it by `resume_argv_for_completion`.
        elif step.name == "complete" and not _lstat_exists(checkpoint_p):
            _require_unfinished_attempt_as_now(step, store_id, resolved_root, starting, started_inputs)
    elif rule is not None:
        received = release_identity.store_digest(partial_store_p)
        started_inputs = release_identity.input_evidence(
            release_identity.own_inputs(step, paths.store_path(store_id, root=resolved_root))
        )
        # Snakemake runs this job only once it has recorded `complete`'s: the completion's
        # start record, kept until then, has done its work (#627).
        if release_identity.record_succeeded(read_record(paths.record_path(store_id, "complete", root=resolved_root))):
            _remove_path_if_exists(paths.completion_start_path(store_id, root=resolved_root))

    if finished is not None:
        # Its output was verified, and still is: it is recorded now, not made again.
        receipt = finished["evidence"]
        recorded = StepResult(
            step=step.name,
            store_id=store_id,
            exit_code=0,
            success=True,
            start_time=str(finished.get("start_time") or ""),
            end_time=str(finished.get("end_time") or ""),
            elapsed_seconds=float(finished.get("elapsed_seconds") or 0.0),
            argv=list(finished["argv"]),
            planned_argv=list(step.argv),
            inputs=[str(p) for p in step.inputs],
            outputs=[str(p) for p in step.outputs],
            opengwasdb_rev=str(finished["opengwasdb_rev"]),
            opengwasdb_version=str(finished.get("opengwasdb_version") or UNAVAILABLE),
            opengwasdb_executable=str(finished.get("opengwasdb_executable") or UNAVAILABLE),
            stdout=str(finished.get("stdout") or ""),
            stderr=str(finished.get("stderr") or "")
            + f"\n[ogstores] recorded on retry at {utc_timestamp()}: its verified receipt still holds (#627)",
            record_path=str(record_p),
            evidence=receipt,
        )
        # The start record stays until Snakemake has recorded this job (`_acknowledged`).
        write_record_atomically(recorded.to_dict(), record_p)
        return recorded

    # 4. Clean up stale partial store before starting a fresh build (unless explicit resume)
    if is_producing and _lstat_exists(partial_store_p) and not resume:
        _assert_real_directory(partial_store_p, "partial store")
        if partial_store_p.is_dir():
            shutil.rmtree(partial_store_p)
        elif _lstat_exists(partial_store_p):
            partial_store_p.unlink()
        fsync_dir(partial_store_p.parent)

    # 5. Prepare executed argv (with staging rewrite) and provenance
    try:
        if increment:
            executed_argv = (
                increment_resume_argv(step, increment_outputs[0]) if increment_resume and increment_outputs
                else list(step.argv)
            )
        elif is_variant_reference:
            if ref_target_p is None:
                raise ValueError(
                    f"Step {step.name!r} requires a declared output path to extract to"
                )
            executed_argv = rewrite_argv_for_variant_reference(step, ref_target_p)
        else:
            executed_argv = rewrite_argv_for_staging(step, store_id, artifact_root=resolved_root)
            executed_argv = resume_argv_for_completion(step, executed_argv, store_id, resolved_root, env=env,
                                                       inputs=started_inputs)
            if continue_build:
                executed_argv = continued_build_argv(step, executed_argv)
    except ResumeRefusedError:
        # A refused resume writes nothing: the interrupted run's record is the
        # evidence a later resume is judged by, so it stays as it was (#410).
        raise
    except ValueError as rewrite_err:
        # Preflight failure record: write failed record before raising
        err_res = StepResult(
            step=step.name,
            store_id=store_id,
            exit_code=1,
            success=False,
            start_time=utc_timestamp(),
            end_time=utc_timestamp(),
            elapsed_seconds=0.0,
            argv=list(step.argv),
            planned_argv=list(step.argv),
            inputs=[str(p) for p in step.inputs],
            outputs=[str(p) for p in step.outputs],
            opengwasdb_rev=UNAVAILABLE,
            opengwasdb_version=UNAVAILABLE,
            opengwasdb_executable=UNAVAILABLE,
            stdout="",
            stderr=str(rewrite_err),
            record_path=str(record_p),
            published_store=None,
        )
        write_record_atomically(err_res.to_dict(), record_p)
        raise rewrite_err

    planned_argv = list(step.argv)
    command = required_engine.executable if required_engine is not None else (executed_argv or [""])[0]
    ogdb_exe = get_opengwasdb_executable(command, env=env) if executed_argv else UNAVAILABLE
    ogdb_rev = get_opengwasdb_revision(executable=ogdb_exe, env=env)
    ogdb_ver = get_opengwasdb_version(executable=ogdb_exe, env=env)
    if required_engine is not None and (ogdb_exe, ogdb_rev) != (
        required_engine.executable, required_engine.commit,
    ):
        raise ValueError(f"{step.name}: the verified engine {required_engine.commit} at {command} changed")

    # Variant-reference skip-if-provided: an artifact already on disk (a shared
    # or pre-computed reference) is used as-is, so no subprocess is launched and
    # the record states the skip explicitly. Existence is a runtime fact, which
    # is why the planner never checks it (#145/#147). The one exception is an
    # artifact from before opengwasdb v0.6.0, which every reader there refuses:
    # it is refused here, by its header alone, and left in place.
    if is_variant_reference and ref_target_p is not None and _lstat_exists(ref_target_p):
        skipped_at = utc_timestamp()
        # A provided artifact the pinned engine refuses is not provided (#354 there).
        try:
            refuse_unmarked_variant_reference(step.name, ref_target_p)
        except UnmarkedVariantReferenceError as refusal:
            refused = StepResult(
                step=step.name,
                store_id=store_id,
                exit_code=1,
                success=False,
                start_time=skipped_at,
                end_time=skipped_at,
                elapsed_seconds=0.0,
                argv=planned_argv,
                planned_argv=planned_argv,
                inputs=[str(p) for p in step.inputs],
                outputs=[str(p) for p in step.outputs],
                opengwasdb_rev=ogdb_rev,
                opengwasdb_version=ogdb_ver,
                opengwasdb_executable=ogdb_exe,
                stdout="",
                stderr=str(refusal),
                record_path=str(record_p),
                published_store=None,
            )
            write_record_atomically(refused.to_dict(), record_p)
            raise
        skip_result = StepResult(
            step=step.name,
            store_id=store_id,
            exit_code=0,
            success=True,
            start_time=skipped_at,
            end_time=skipped_at,
            elapsed_seconds=0.0,
            argv=planned_argv,
            planned_argv=planned_argv,
            inputs=[str(p) for p in step.inputs],
            outputs=[str(p) for p in step.outputs],
            opengwasdb_rev=ogdb_rev,
            opengwasdb_version=ogdb_ver,
            opengwasdb_executable=ogdb_exe,
            stdout="",
            stderr="",
            record_path=str(record_p),
            published_store=None,
            skipped=True,
            skip_reason="provided",
        )
        write_record_atomically(skip_result.to_dict(), record_p)
        return skip_result

    _record_completion_start(step, executed_argv, store_id, resolved_root, ogdb_rev, inputs=started_inputs)
    if increment_start is not None:
        increment_start[0].parent.mkdir(parents=True, exist_ok=True)
        write_record_atomically({**increment_start[1], "opengwasdb_rev": ogdb_rev}, increment_start[0])

    # A test-only pause or crash point: the step's record is gone and its
    # command has not started, so a run stopped here is mid-step (#195).
    fault_boundary(f"{step.name}-started")

    # 6. Execute subprocess in its own process group and capture timing/outputs
    start_dt = datetime.datetime.now(datetime.timezone.utc)
    start_time_iso = utc_timestamp(start_dt)
    t0 = time.monotonic()

    stdout_captured = ""
    stderr_captured = ""
    exit_code = 0
    interrupted = False
    proc_error: BaseException | None = None
    exec_status_text = ""
    proc: subprocess.Popen[str] | None = None
    pgid: int | None = None
    liveness_read: int | None = None
    liveness_write: int | None = None
    exec_status_read: int | None = None
    exec_status_write: int | None = None

    try:
        # The build runs under a supervisor that leads the isolated session and
        # holds the read end of a parent-liveness pipe. The write end stays
        # private to this process (non-inheritable), so an abrupt death of this
        # process -- SIGKILL included -- closes it and the supervisor tears the
        # detached group down before a retry can collide with it. A second pipe
        # reports a failed exec (missing / non-executable command) back with its
        # errno, so the exception type and record stay unchanged.
        liveness_read, liveness_write = os.pipe()
        exec_status_read, exec_status_write = os.pipe()
        launch_argv = [ogdb_exe, *executed_argv[1:]] if required_engine else executed_argv
        spawn_argv = _supervised_command(launch_argv, liveness_read, exec_status_write)

        proc = subprocess.Popen(
            spawn_argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=step_env(env, store_id, resolved_root, scratch=increment_tmp),
            cwd=str(cwd) if cwd is not None else None,
            start_new_session=True,  # Supervisor (and its build) lead a new process group
            pass_fds=(liveness_read, exec_status_write, *lock_fds),
        )
        os.close(liveness_read)
        liveness_read = None
        os.close(exec_status_write)
        exec_status_write = None
        pgid = os.getpgid(proc.pid)
        stdout_captured, stderr_captured = proc.communicate(timeout=timeout)
        exit_code = proc.returncode

        # Process-group cleanup on nonzero returncode: terminate/kill any surviving child workers
        if exit_code != 0 and pgid is not None:
            out_extra, err_extra = _terminate_process_group(pgid, proc, timeout=1.0)
            stdout_captured = (stdout_captured or "") + out_extra
            stderr_captured = (stderr_captured or "") + err_extra
    except FileNotFoundError as fnf:
        exit_code = 127
        stderr_captured = f"Command not found: {executed_argv[0]} ({fnf})"
        proc_error = fnf
    except subprocess.TimeoutExpired as toe:
        if pgid is not None:
            out_extra, err_extra = _terminate_process_group(pgid, proc, timeout=1.0)
            stdout_captured = (stdout_captured or "") + out_extra
            stderr_captured = (stderr_captured or "") + err_extra + f"\nCommand timed out after {timeout}s"
        exit_code = -signal.SIGKILL
        proc_error = toe
    except KeyboardInterrupt as ki:
        interrupted = True
        if pgid is not None:
            out_extra, err_extra = _terminate_process_group(pgid, proc, timeout=2.0)
            stdout_captured = (stdout_captured or "") + out_extra
            stderr_captured = (stderr_captured or "") + err_extra + "\nExecution interrupted by SIGINT / KeyboardInterrupt"
        exit_code = 130
        proc_error = ki
    except BaseException as exc:
        if pgid is not None:
            out_extra, err_extra = _terminate_process_group(pgid, proc, timeout=1.0)
            stdout_captured = (stdout_captured or "") + out_extra
            stderr_captured = (stderr_captured or "") + err_extra
        exit_code = 1
        stderr_captured = (stderr_captured or "") + f"\n{exc}"
        proc_error = exc
    finally:
        # Drop our own copy of the exec-status write end first: if Popen itself
        # raised, this process still holds it and reading the status pipe would
        # otherwise block forever waiting for an EOF the supervisor never sends.
        if exec_status_write is not None:
            try:
                os.close(exec_status_write)
            except OSError:
                pass
            exec_status_write = None
        # A written errno means the supervisor could not exec the real command.
        # Empty (EOF) means it did, or was itself terminated first.
        if exec_status_read is not None:
            exec_status_text = _read_exec_status(exec_status_read)
        # Closing the liveness write end lets the supervisor observe this
        # process's exit; by here the build has already been reaped or terminated.
        for fd in (exec_status_read, liveness_read, liveness_write):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        elapsed_seconds = round(time.monotonic() - t0, 3)
        end_dt = datetime.datetime.now(datetime.timezone.utc)
        end_time_iso = utc_timestamp(end_dt)

    # A failed exec inside the supervisor is reported by errno. Rebuild the
    # exception the old direct Popen raised, so its class, exit code, stderr,
    # and the resulting MissingCommandError / StepExecutionError are unchanged.
    if exec_status_text and executed_argv:
        try:
            exec_err_no = int(exec_status_text)
        except ValueError:
            exec_err_no = 0
        if exec_err_no:
            exec_error = OSError(exec_err_no, os.strerror(exec_err_no), executed_argv[0])
            proc_error = exec_error
            if isinstance(exec_error, FileNotFoundError):
                exit_code = 127
                stderr_captured = f"Command not found: {executed_argv[0]} ({exec_error})"
            else:
                exit_code = 1
                stderr_captured = (stderr_captured or "") + f"\n{exec_error}"

    success = (exit_code == 0 and not interrupted and proc_error is None)
    published_store_str: str | None = None
    publication_error: BaseException | None = None

    # 7a. Variant-reference: atomically publish the staged artifact, or remove
    # the staged file on failure so no incomplete reference is left behind.
    if is_variant_reference and ref_target_p is not None:
        ref_partial_p = variant_reference_partial_path(ref_target_p)
        if success:
            if not _lstat_exists(ref_partial_p):
                success = False
                exit_code = 1
                err_msg = (
                    f"Step {step.name!r} exited with code 0 but produced no staged "
                    f"artifact at {ref_partial_p}"
                )
                stderr_captured = (stderr_captured or "") + f"\n{err_msg}"
                proc_error = FileNotFoundError(err_msg)
            else:
                try:
                    os.replace(ref_partial_p, ref_target_p)
                    fsync_dir(ref_target_p.parent)
                except BaseException as exc:
                    success = False
                    exit_code = 1
                    stderr_captured = (
                        stderr_captured or ""
                    ) + f"\nVariant reference publish error: {exc}"
                    proc_error = exc
                    _remove_path_if_exists(ref_partial_p)
        else:
            _remove_path_if_exists(ref_partial_p)

    # 7. Verify partial output on exit code 0 for store-producing steps
    if success and is_producing:
        _assert_real_directory(partial_store_p, "partial store")
        if not _lstat_exists(partial_store_p):
            success = False
            exit_code = 1
            err_msg = (
                f"Step {step.name!r} exited with code 0 but failed to produce "
                f"canonical partial store artifact at {partial_store_p}"
            )
            stderr_captured = (stderr_captured or "") + f"\n{err_msg}"
            proc_error = FileNotFoundError(err_msg)

    # Whether its engine removed its checkpoint, read as it exited (#627).
    checkpoint_removed = not _lstat_exists(paths.completion_checkpoint_path(store_id, root=resolved_root))

    # A gated sequence's step records what it did, taken from its own run (#627).
    evidence: dict[str, Any] | None = None
    if success and rule is not None:
        try:
            if received is None:
                evidence = release_identity.producer_evidence(
                    step, executed_argv, ogdb_rev, started_inputs, partial_store_p,
                )
            else:
                evidence = release_identity.later_step_evidence(
                    step, received, started_inputs, paths.store_path(store_id, root=resolved_root), partial_store_p,
                )
        except release_identity.ReleaseIdentityError as exc:
            success = False
            exit_code = 1
            stderr_captured = (stderr_captured or "") + f"\nEvidence error: {exc}"

    # Only output its checks verified after the exit is reusable: the receipt is durable before
    # the success record, and a rejected or unfinished check writes none (#627).
    if success and evidence is not None and received is None and is_producing and step.name == "complete":
        _record_verified_completion(store_id, resolved_root, {
            "exit_code": exit_code,
            "checkpoint_removed": checkpoint_removed,
            "argv": list(executed_argv),
            "start_time": start_time_iso,
            "end_time": end_time_iso,
            "elapsed_seconds": elapsed_seconds,
            "opengwasdb_rev": ogdb_rev,
            "opengwasdb_version": ogdb_ver,
            "opengwasdb_executable": ogdb_exe,
            "stdout": stdout_captured or "",
            "stderr": stderr_captured or "",
            "evidence": evidence,
        })

    if success and increment and increment_outputs is not None:
        try:
            for output in increment_outputs:
                paths.require_unlinked_stage_path(output, resolved_root)
                paths.require_local_stage_links(output, resolved_root, writable=True)
                kind = output.is_file if increment.group(2) == "observed-view-check" else output.is_dir
                if not kind():
                    raise ValueError(f"Increment step produced no expected artifact at {output}")
        except ValueError as exc:
            success = False
            exit_code = 1
            stderr_captured = (stderr_captured or "") + f"\n{exc}"

    # 8. Terminal publication (permitted only on validate step when publish=True)
    if success and publish:
        try:
            _safe_publish_partial_store(
                partial_store_p,
                target_store_p,
                backup_store_p,
                force=force,
            )
            published_store_str = str(target_store_p)
        except BaseException as exc:
            success = False
            exit_code = 1 if exit_code == 0 else exit_code
            stderr_captured = (stderr_captured or "") + f"\nPublication error: {exc}"
            publication_error = exc

    # 9. Construct StepResult and atomically write record
    result = StepResult(
        step=step.name,
        store_id=store_id,
        exit_code=exit_code,
        success=success,
        start_time=start_time_iso,
        end_time=end_time_iso,
        elapsed_seconds=elapsed_seconds,
        argv=executed_argv,
        planned_argv=planned_argv,
        inputs=[str(p) for p in step.inputs],
        outputs=[str(p) for p in step.outputs],
        opengwasdb_rev=ogdb_rev,
        opengwasdb_version=ogdb_ver,
        opengwasdb_executable=ogdb_exe,
        stdout=stdout_captured or "",
        stderr=stderr_captured or "",
        record_path=str(record_p),
        published_store=published_store_str,
        evidence=evidence,
    )

    write_record_atomically(result.to_dict(), record_p)
    # A test-only crash point: the step's record is written, and Snakemake has not yet
    # acknowledged its job, so a run killed here leaves the record marked incomplete (#627).
    fault_boundary(f"{step.name}-recorded")

    # A finished completion, fresh or resumed, has no checkpoint left to resume. A gated
    # one's start record, which holds its verified receipt, stays until Snakemake has recorded the
    # job: a worker that dies first makes Snakemake remove the success record, and the
    # retry needs that evidence (#627). The next gated step removes it. Any other goes now.
    if (success and rule is None and step.name == "complete"
            and executed_argv[1:2] in ([c] for pair in RESUMES.items() for c in pair)):
        _remove_path_if_exists(paths.completion_start_path(store_id, root=resolved_root))

    # 10. Re-raise interruption, missing command, publication error, or StepExecutionError
    if interrupted:
        raise KeyboardInterrupt(f"Step {step.name!r} execution was interrupted")

    if isinstance(proc_error, FileNotFoundError):
        if check:
            raise MissingCommandError(
                f"Step {step.name!r} for {store_id} failed: {proc_error}",
                result,
            )

    if publication_error is not None and check:
        raise StepExecutionError(
            f"Step {step.name!r} for {store_id} publication failed:\n{publication_error}",
            result,
        )

    if not success and check:
        raise StepExecutionError(
            _step_failure_message(step, store_id, executed_argv, exit_code, stdout_captured, stderr_captured),
            result,
        )

    return result


def _step_failure_message(
    step: Step, store_id: str, executed_argv: list[str], exit_code: int, stdout: str, stderr: str
) -> str:
    """What a failed step raises with: the Observed-View Check's reading of its verdict, or the step's stderr."""
    if step.name == OBSERVED_VIEW_CHECK_STEP:
        return observed_view_check_failure(step, store_id, executed_argv, exit_code, stdout or "", stderr or "")
    return f"Step {step.name!r} for {store_id} failed with exit code {exit_code}:\n{stderr}"


def first_json_object(text: str) -> dict[str, Any]:
    """The verdict a step printed on stdout: the first JSON object in `text` (#306, #309).

    The first, because `execute_step` may capture a step that exits non-zero
    twice: whatever follows the first object, a second copy or anything else,
    is not read. Leading whitespace is skipped. Raises ValueError when `text`
    does not start with a JSON value, or when that value is not an object.
    """
    value, _ = json.JSONDecoder().raw_decode(text.lstrip())
    if not isinstance(value, dict):
        raise ValueError(f"a JSON {type(value).__name__}, not an object")
    return value


def _counted(value: Any) -> str:
    """One counter as the message reads it: `unchecked` where no cell was inspected.

    A runtime that did not compare a part writes that part's counters as `null`
    (opengwasdb#375) and one that compared it writes an integer; both are read here, so
    the message does not depend on the pinned runtime. An unchecked counter is never
    rendered as `None` and never as 0, which would read as a clean census.
    """
    return "unchecked" if value is None else str(value)


def _observed_view_failure_counts(verdict: Mapping[str, Any]) -> str:
    """Each name in a verdict's `failures`, with its count where the verdict holds one.

    A Dense verdict's counters are in `totals`. A Hybrid verdict (opengwasdb
    #295) names each failure after the part that counted it, `dense.`,
    `overflow.` or `crossovers.`, and that part holds its `totals`:
    `components.dense`, `components.overflow` (whose counters over every
    Analysis are in `all_analyses`) or `crossovers`. The axis and Analyses
    failures carry their counts elsewhere: the part's
    `axis.parent_rows_unmapped` and `axis.order_preserved`, the Overflow's
    `axis.child_dense_rows_unshared` and `axis.child_dense_order_preserved`,
    and `analyses.identical`. A counter the verdict holds as `null` was not
    inspected, and is named `unchecked` (opengwasdb#375). A failure of a part
    this reading does not know is named alone, so it never hides the other counts.
    """
    analyses = verdict["analyses"]
    named: list[str] = []
    for name in verdict["failures"]:
        part, _, counter = name.rpartition(".")
        prefix = f"{part}." if part else ""
        if not part:
            section = verdict
        elif part == "crossovers":
            section = verdict["crossovers"]
        else:
            section = verdict.get("components", {}).get(part)
        if section is None:
            named.append(name)
        elif counter == "parent_rows_unmapped":
            named.append(f"{name}={section['axis']['parent_rows_unmapped']}")
        elif counter == "order_not_preserved":
            named.append(f"{prefix}order_preserved={str(section['axis']['order_preserved']).lower()}")
        elif counter == "child_dense_rows_not_on_shared_axis":
            axis = section["axis"]
            named.append(
                f"{prefix}child_dense_rows_unshared={axis['child_dense_rows_unshared']} "
                f"(child_dense_order_preserved={str(axis['child_dense_order_preserved']).lower()})"
            )
        elif name == "analyses_mismatch":
            named.append(
                f"analyses_identical={str(analyses['identical']).lower()} "
                f"(n_parent={analyses['n_parent']}, n_child={analyses['n_child']})"
            )
        else:
            totals = {**section["totals"], **section.get("all_analyses", {})}
            named.append(f"{name}={_counted(totals[counter])}" if counter in totals else name)
    return ", ".join(named)


def observed_view_check_failure(
    step: Step, store_id: str, argv: list[str], exit_code: int, stdout: str, stderr: str
) -> str:
    """What the operator reads when the Observed-View Check does not pass (ADR 0037).

    Every message names where the verdict is kept. Exit 1 is a mismatch: the
    command printed its verdict, so the message names the failing counters
    with their counts. Exit 2 is a refusal, which prints no verdict: it is
    reported as one, with the command's stderr. A verdict that cannot be read
    from stdout is said to be unreadable, with the reason and the start of
    stdout, never replaced by a generic failure.
    """
    where = f"Step {step.name!r} for {store_id}"
    output = argv[argv.index("--output") + 1] if "--output" in argv else "(no --output)"
    if exit_code == 2:
        return f"{where} was refused by {step.argv[1]} (exit 2); verdict: {output}\n{stderr}"
    try:
        failing = _observed_view_failure_counts(first_json_object(stdout))
    except (ValueError, KeyError, TypeError) as exc:
        return (
            f"{where} failed with exit code {exit_code}; verdict unreadable: {exc!r}; "
            f"verdict: {output}; stdout begins {stdout[:200]!r}\n{stderr}"
        )
    return (
        f"{where} found the completed Store differs from the published one in what was observed "
        f"(exit {exit_code}); failing counters: {failing or 'none named'}; verdict: {output}\n"
        f"Nothing was published and the published Store is as it was.\n{stderr}"
    )


def run_step(
    step: Step,
    store_id: str | None = None,
    *,
    bundle: Bundle | None = None,
    artifact_root: Path | str | None = None,
    force: bool = False,
    check: bool = True,
    resume: bool = False,
    publish: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    timeout: float | None = None,
    release_run: str | None = None,
) -> StepResult:
    """Alias for execute_step."""
    return execute_step(
        step=step,
        store_id=store_id,
        bundle=bundle,
        artifact_root=artifact_root,
        force=force,
        check=check,
        resume=resume,
        publish=publish,
        env=env,
        cwd=cwd,
        timeout=timeout,
        release_run=release_run,
    )


def run_plan(
    steps: list[Step],
    store_id: str | None = None,
    *,
    bundle: Bundle | None = None,
    artifact_root: Path | str | None = None,
    force: bool = False,
    check: bool = True,
    resume: bool = False,
    publish: bool = True,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    timeout: float | None = None,
) -> list[StepResult]:
    """Execute a list of planned Steps sequentially in a staged release transaction.

    Stops immediately upon any step failure even in check=False result-returning mode.
    Publishes the staged .partial store to final store.opengwasdb on terminal 'validate'
    step success if publish=True. Rejects plans lacking a terminal 'validate' step if publish=True.
    """
    if publish:
        has_validate = any(step.name == "validate" for step in steps)
        if not has_validate:
            raise ValueError(
                "Publication rejected: plan lacks a terminal 'validate' step. "
                "Set publish=False or ensure 'validate' step is included."
            )

    results: list[StepResult] = []

    for step in steps:
        is_validate = (step.name == "validate")
        step_publish = publish if is_validate else False

        res = execute_step(
            step=step,
            store_id=store_id,
            bundle=bundle,
            artifact_root=artifact_root,
            force=force,
            check=check,
            resume=resume,
            publish=step_publish,
            env=env,
            cwd=cwd,
            timeout=timeout,
        )
        results.append(res)
        if not res.success:
            # Stop immediately on failure: do not execute subsequent steps or publish
            break

    return results


__all__ = [
    "ForceSnapshotPendingError",
    "KILL_AT_ENV",
    "ENTRY_POINT_PID_ENV",
    "KILL_GROUP_AT_ENV",
    "PAUSE_AT_ENV",
    "PAUSE_FILE_ENV",
    "PREFLIGHTED_SCHEDULE_ENV",
    "PREFLIGHTED_SCHEDULE_MAX",
    "MissingCommandError",
    "PublicationPendingError",
    "STORE_PRODUCING_STEPS",
    "ResumeRefusedError",
    "StepExecutionError",
    "StepResult",
    "StoreExistsError",
    "UNAVAILABLE",
    "VALID_STEP_NAMES",
    "VARIANT_REFERENCE_STEP",
    "archive_force_snapshot",
    "argv_change",
    "completing_own_stores",
    "execute_step",
    "fault_boundary",
    "first_json_object",
    "force_requested",
    "forced_by_transaction",
    "forced_releases",
    "get_opengwasdb_executable",
    "get_opengwasdb_revision",
    "get_opengwasdb_version",
    "is_exact_commit_hash",
    "is_store_producing_step",
    "job_record",
    "load_record",
    "pending_force_snapshots",
    "preflighted_schedule",
    "prepare_release_run",
    "read_record",
    "snapshot_records",
    "utc_timestamp",
    "write_record_atomically",
    "fsync_dir",
    "REWRITE_RELEASE_STEP",
    "publish_store",
    "record_text",
    "refuse_pending_force_snapshots",
    "refuse_rebuilding_published_releases",
    "refuse_unevidenced_schedule",
    "restore_force_snapshot",
    "resume_argv_for_completion",
    "increment_resume_argv",
    "rewrite_argv_for_staging",
    "rewrite_argv_for_variant_reference",
    "run_plan",
    "run_step",
    "settle_force_snapshots",
    "utc_stamp",
    "validate_step_name",
    "variant_reference_partial_path",
]
