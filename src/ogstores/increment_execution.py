"""Prepare and prove an accepted Increment beside its published Store (ADR 0045 §6)."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Iterator

from ogstores import amendment, bundle, engine, increment, kept_steps, manifest, paths, plan, register, resources, run, runtime, staged_publication
from ogstores.increment_recovery import step_records_sha256
from ogstores.increment_plan import IncrementPlan, plan_increment, same_but_build_workers
from ogstores.release import ReleaseLocks
from ogstores.source_record import cpra_naming_identity
from ogstores.store_info import run_engine, run_engine_json


class IncrementExecutionRefused(ValueError):
    """The Increment cannot be staged or its evidence cannot be accepted."""


@dataclass(frozen=True)
class StagedIncrement:
    """The staged Store and native evidence the publication transaction will check again."""

    candidate: Path
    source: dict[str, Any]
    splice_plan: run.StepResult
    records: tuple[run.StepResult, ...]
    report: dict[str, Any]
    status: str
    warnings: list[str]
    accepted_content_sha256: str
    number: int


@dataclass(frozen=True)
class IncrementPreflight:
    """The read-only staging plan, bound to the accepted Increment and its parent."""

    release: bundle.Bundle
    number: int
    plan: IncrementPlan
    engine: engine.EngineIdentity
    source: dict[str, Any]
    cpra_record: dict[str, Any] | None
    accepted_content_sha256: str
    register_record: dict[str, Any]
    parent_generation: tuple[tuple[int, int, int], ...]


def _info(path: Path, executable: str) -> dict[str, Any]:
    return run_engine_json([executable, "info", str(path), "--format", "json", "--fingerprint"])


def _object(text: str, where: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise IncrementExecutionRefused(f"{where} did not contain one JSON object: {exc}") from exc
    if not isinstance(value, dict):
        raise IncrementExecutionRefused(f"{where} did not contain one JSON object")
    return value


def _require_active_format(store_id: str, format_version: object) -> None:
    active = runtime.REQUIRED_FORMAT_VERSION
    supported = {"0.3.0", "0.3.1"} if active == "0.3.0" else {active}
    if not isinstance(format_version, str) or format_version not in supported:
        raise IncrementExecutionRefused(
            f"{store_id} format {format_version!r} does not match the active {active} Stores runtime"
        )


def _validate_source(b: bundle.Bundle, source: dict[str, Any]) -> None:
    expected = {
        "store_id": b.store_id,
        "primary_layout": b.layout,
        "completion_state": "reference_completed",
        "association_coverage": b.association_coverage,
    }
    for key, wanted in expected.items():
        if source.get(key) != wanted:
            raise IncrementExecutionRefused(
                f"published {b.store_id} reports {key}={source.get(key)!r}, expected {wanted!r}"
            )
    if not isinstance(source.get("release_id"), str) or not source["release_id"]:
        raise IncrementExecutionRefused(f"published {b.store_id} has no release ID")
    _require_active_format(b.store_id, source.get("format_version"))
    count = source.get("n_analyses")
    if type(count) is not int or count < 1:
        raise IncrementExecutionRefused(f"{b.store_id} has no valid Analysis count")
    fingerprint = source.get("fingerprint")
    if not isinstance(fingerprint, dict) or not fingerprint.get("sha256"):
        raise IncrementExecutionRefused(f"published {b.store_id} has no content fingerprint")


def _check_verdict(b: bundle.Bundle, change: increment.Increment, report: dict[str, Any],
                   record: run.StepResult,
) -> tuple[str, list[str]]:
    status, warnings, errors = register.validate_verdict({
        **record.to_dict(), "stdout": json.dumps(report.get("validate")),
    })
    if errors:
        raise IncrementExecutionRefused("splice validation failed: " + "\n".join(errors))
    inherited = (b.validation or {}).get("warnings", [])
    if not isinstance(inherited, list) or not all(isinstance(warning, str) for warning in inherited):
        raise IncrementExecutionRefused("the replaced Validation Record's warnings are malformed")
    accepted = set(inherited) | {item["message"] for item in change.document.get("accepted_warnings") or []}
    if unexpected := sorted(set(warnings) - accepted):
        raise IncrementExecutionRefused("splice reported unaccepted warnings:\n" + "\n".join(unexpected))
    return status, warnings


def _require_accepted_content(b: bundle.Bundle, number: int, expected: str) -> increment.Increment:
    change = increment.get(b, number)
    document = change.document
    acceptance = document.get("acceptance")
    if (
        change.status != "accepted"
        or not isinstance(acceptance, dict)
        or acceptance.get("content_sha256") != expected
        or increment.content_sha256(change.root) != expected
    ):
        raise IncrementExecutionRefused("the accepted Increment changed during execution")
    return change


def _bind_cpra_source(change: increment.Increment, source: dict[str, Any]) -> dict[str, Any] | None:
    if source["format_version"] != increment.CPRA_SOURCE_RECORD_VERSION:
        return None
    record_path = change.root / increment.SOURCE_RECORD_FILE
    record = _object(record_path.read_text(encoding="utf-8"), str(record_path))
    expected = {
        "format_version": source["format_version"],
        "store_id": source["store_id"],
        "release_id": source["release_id"],
        "source_fingerprint": source["fingerprint"],
        "cpra_normal_form": source["cpra_normal_form"],
        "dbsnp": cpra_naming_identity(source["provenance"]),
        "ld_panel_digest": source["provenance"]["completion"]["ld_panel_digest"],
    }
    for name, value in expected.items():
        if record.get(name) != value:
            raise IncrementExecutionRefused(f"accepted CPRA source record disagrees with the parent {name}")
    return record


def _run_increment_steps(
    b: bundle.Bundle, root: Path, plan: IncrementPlan, identity: engine.EngineIdentity, *,
    number: int, accepted: str, timeout: float | None, lock_fds: tuple[int, ...],
) -> tuple[run.StepResult, tuple[run.StepResult, ...]]:
    _require_accepted_content(b, number, accepted)
    if plan.source_manifest is not None:
        assert plan.build_manifest is not None and plan.build_exclusions is not None
        for file in (plan.build_manifest, plan.build_exclusions):
            paths.require_unlinked_stage_path(file, root)
            paths.require_stage_write_path(file, root)
        if not manifest.build_manifest_is_current(
            plan.source_manifest, plan.build_manifest, plan.build_exclusions,
        ):
            if any(os.path.lexists(file) for file in (plan.build_manifest, plan.build_exclusions)):
                # Changed, or one of the pair only: a run stopped between writing the two (#647).
                raise IncrementExecutionRefused(
                    f"the private Increment build manifest {plan.build_manifest} or exclusions "
                    f"{plan.build_exclusions} changed, or only one of them was written. Nothing was run, moved or "
                    f"deleted. {start_afresh_advice(b.store_id, number)}"
                )
            manifest.materialise_build_manifest(plan.source_manifest, plan.build_manifest, plan.build_exclusions)

    def execute(step: run.Step) -> run.StepResult:
        _require_accepted_content(b, number, accepted)
        paths.require_no_serving_aliases((paths.store_dir(b.store_id, root),))
        attempt = decide_attempt(step, b.store_id, number, root, identity.commit, accepted)
        return _carry_out(attempt, step, b.store_id, number, root, identity, accepted, timeout, lock_fds)

    records = []
    for step in plan.steps[:-1]:
        record = execute(step)
        if step.argv[1] == "check-observed-view":
            verdict = _object(step.outputs[0].read_text(encoding="utf-8"), str(step.outputs[0]))
            if verdict.get("passed") is not True:
                raise IncrementExecutionRefused(f"{step.outputs[0]} did not record a passing Observed View")
        records.append(record)
    splice = plan.steps[-1]
    planning = replace(splice, name=f"{splice.name}-plan", argv=plan.splice_plan_argv, outputs=[])
    # Recovery is decided before the plan, which the engine refuses beside an existing staged
    # copy (#647 review 2): a recorded splice keeps its verified plan record, and an unrecorded
    # staged copy is set aside first. The build and completion are kept either way.
    _require_accepted_content(b, number, accepted)
    paths.require_no_serving_aliases((paths.store_dir(b.store_id, root),))
    attempt = decide_attempt(splice, b.store_id, number, root, identity.commit, accepted)
    if attempt.action == "reuse":
        preflight = _recorded_plan(planning, b.store_id, number, root, identity.commit)
    else:
        if attempt.set_aside:
            stamp = run.utc_stamp()
            for path in attempt.set_aside:
                _set_aside(path, stamp)
            attempt = replace(attempt, set_aside=())
        preflight = execute(planning)
    _object(preflight.stdout, preflight.record_path)
    records.append(_carry_out(attempt, splice, b.store_id, number, root, identity, accepted, timeout, lock_fds))
    return preflight, tuple(records)


def _recorded_plan(planning: run.Step, store_id: str, number: int, root: Path, commit: str) -> run.StepResult:
    """A recorded splice's own plan record, held to this plan and engine; never planned again (#647)."""
    record_p = paths.record_path(store_id, planning.name, root)
    try:
        record = run.read_record(record_p)
    except ValueError as exc:
        raise IncrementExecutionRefused(f"{exc}. {start_afresh_advice(store_id, number)}") from exc
    if not (isinstance(record, dict) and record.get("success") is True
            and record.get("planned_argv") == list(planning.argv) and record.get("opengwasdb_rev") == commit):
        raise IncrementExecutionRefused(
            f"the splice is recorded, but its plan record {record_p} is missing, failed, or another plan's or "
            f"engine's. Nothing was run, moved or deleted. {start_afresh_advice(store_id, number)}")
    _note(f"{planning.name}: {record_p} records it; not run again")
    names = {field.name for field in fields(run.StepResult)}
    return run.StepResult(**{key: value for key, value in record.items() if key in names})


#: The Increment steps whose engine checkpoints beside its destination, and so resume (#647).
CHECKPOINTED: tuple[str, ...] = ("build", "complete")
#: The steps that write a start record before their engine launches: those, and the splice.
STARTED: tuple[str, ...] = (*CHECKPOINTED, "splice")
#: The steps an interrupted run is judged at before they run again: those, and the check.
ATTEMPTED: tuple[str, ...] = (*STARTED, "observed-view-check")


def _phase(step: run.Step) -> str | None:
    named = run._INCREMENT_NAME.fullmatch(step.name)
    return named.group(2) if named else None


def increment_start_path(store_id: str, number: int, root: Path, phase: str) -> Path:
    """The start record of an Increment's build or completion: `work/increments/<nnnn>/<phase>.started.json`."""
    return paths.work_dir(store_id, root) / "increments" / increment.directory_name(number) / f"{phase}.started.json"


def start_afresh_advice(store_id: str, number: int) -> str:
    """The documented way to set an Increment's interrupted attempt aside and build again (#647)."""
    return (
        f"To start Increment {increment.directory_name(number)} afresh, run `pixi run publish-increment {store_id} "
        f"--increment {number} --start-afresh` with the same roots: it moves the Increment's checkpoints, start "
        "records, step records, private Stores and what a stopped engine left beside them aside, each kept as "
        "`<name>.set-aside-<UTC>`, and builds again. Nothing is deleted."
    )


@dataclass(frozen=True)
class Attempt:
    """What one Increment step does about what an earlier run of it left (#647).

    `run` starts it (setting `set_aside` aside first, kept); `resume` runs the
    engine's own resume of its checkpoint; `reuse` returns the successful
    record it already has; `record` records a run whose engine finished
    and was stopped before its record was written, from its start record.
    """

    action: str
    why: str = ""
    record: dict[str, Any] | None = None
    set_aside: tuple[Path, ...] = ()


def _read_start(path: Path) -> dict[str, Any] | None:
    try:
        started = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise IncrementExecutionRefused(f"the start record {path} cannot be read: {exc}") from exc
    if not isinstance(started, dict):
        raise IncrementExecutionRefused(f"the start record {path} is not a JSON object")
    return started


def _started_otherwise(started: dict[str, Any], step: run.Step, commit: str, content: str) -> str | None:
    """Why `started` is not this Increment's step as it would start now, or None."""
    planned = started.get("planned_argv")
    if not same_but_build_workers(planned, list(step.argv)):
        change = run.argv_change(planned, list(step.argv)) if isinstance(planned, list) else "no plan recorded"
        return f"it was started from another plan: {change}"
    if started.get("opengwasdb_rev") != commit:
        return f"opengwasdb {started.get('opengwasdb_rev')} started it, not opengwasdb {commit}, the engine installed"
    if started.get("accepted_content_sha256") != content:
        return (f"it was started for accepted content {started.get('accepted_content_sha256')}, not this "
                f"Increment's {content}")
    return None


def decide_attempt(
    step: run.Step, store_id: str, number: int, root: Path, commit: str, content: str,
) -> Attempt:
    """Judge what an interrupted run left for `step`, before it runs again (#647). Writes nothing.

    A build or completion writes a start record before its engine launches
    (its plan, engine and the accepted content, `increment_start_path`), as a
    Store's completion does (#305). What a later run finds is held to it:

    - a successful record and its outputs: reused, not run again. The record of a build or
      completion may be another engine's only where a review keeps it (`kept_steps`);
    - its destination with no successful record (the engine committed it,
      and the run was stopped before recording it): recorded from the start
      record, and a checkpoint its engine had not yet removed set aside;
    - a checkpoint: resumed with the engine's own command
      (`run.increment_resume_argv`), which refuses an input or parameter
      that changed since the checkpoint was written;
    - nothing: a fresh start. A Dense build keeps no checkpoint, so one
      that was interrupted always starts again.

    One whose start record is missing, unreadable or another plan's,
    engine's or accepted content's refuses, naming why and the way to start
    afresh (`start_afresh_advice`); nothing is moved. A leftover engine
    staging directory (`.<destination>.tmp.*`) is not looked at here.
    The check, which no checkpoint holds, is reused when recorded, and its
    verdict, when unrecorded, is set aside for it to run again. The splice
    keeps no checkpoint either: a recorded one is reused, its staged copy
    checked again by the stage; a staged copy it committed and did not
    record (the record holds the splice report the stage needs) is set
    aside, kept, and the splice runs again, the build and completion reused.
    """
    phase = _phase(step)
    if phase not in ATTEMPTED:
        return Attempt("run")
    record_p = paths.record_path(store_id, step.name, root)
    try:
        record = run.read_record(record_p)
    except ValueError as exc:
        raise IncrementExecutionRefused(f"{exc}. {start_afresh_advice(store_id, number)}") from exc
    outputs = list(step.outputs)
    present = [output for output in outputs if os.path.lexists(output)]
    ran = record.get("opengwasdb_rev") if isinstance(record, dict) else None
    recorded = (
        isinstance(record, dict) and record.get("success") is True
        and same_but_build_workers(record.get("planned_argv"), list(step.argv))
        and len(present) == len(outputs)
    )
    if recorded and ran != commit:
        try:
            recorded = kept_steps.is_kept(store_id, number, content, phase, ran, commit, root)
        except kept_steps.KeptStepsError as exc:
            raise IncrementExecutionRefused(f"{exc}. Nothing was run, moved or deleted.") from exc
    if phase == "observed-view-check":
        if recorded:
            return Attempt("reuse", f"{step.name}: {record_p} records it", record=record)
        return Attempt("run", set_aside=tuple(present))
    destination = outputs[0]
    checkpoint = paths.checkpoint_beside(destination)
    start = increment_start_path(store_id, number, root, phase)
    try:
        started = _read_start(start)
    except IncrementExecutionRefused as exc:
        raise IncrementExecutionRefused(
            f"{exc}. Nothing was run, moved or deleted. {start_afresh_advice(store_id, number)}") from exc

    def held(found: str, by: str = commit) -> dict[str, Any]:
        why = (
            f"this workflow has no record of starting it ({start}): it was made outside this workflow, or by "
            "an older one" if started is None else _started_otherwise(started, step, by, content)
        )
        if why is not None:
            raise IncrementExecutionRefused(
                f"{step.name} for {store_id} finds {found}, but {why}. Nothing was run, moved or deleted. "
                f"{start_afresh_advice(store_id, number)}"
            )
        assert started is not None
        return started

    if phase == "splice":
        if recorded:
            held(f"its successful record {record_p}")
            return Attempt("reuse", f"{step.name}: {record_p} records it", record=record)
        if os.path.lexists(destination):
            held(f"the staged copy {destination}, which no successful record names")
            return Attempt(
                "run", f"{step.name}: its engine committed {destination} and the run was stopped before its record; "
                "spliced again", set_aside=(destination,),
            )
        return Attempt("run")
    has_checkpoint = os.path.lexists(checkpoint)
    if recorded and not has_checkpoint:
        held(f"its successful record {record_p}", by=str(ran))  # this engine, or one a review keeps it from
        return Attempt("reuse", f"{step.name}: {record_p} records it", record=record)
    if os.path.lexists(destination):
        found = f"its destination {destination}, which no successful record names"
        evidence = held(found)
        if missing := [str(output) for output in outputs if not os.path.lexists(output)]:
            raise IncrementExecutionRefused(
                f"{step.name} for {store_id} finds {found}, without {', '.join(missing)}. Nothing was run, moved "
                f"or deleted. {start_afresh_advice(store_id, number)}"
            )
        return Attempt(
            "record", f"{step.name}: its engine committed {destination}; recorded from {start}",
            record=evidence, set_aside=(checkpoint,) if has_checkpoint else (),
        )
    if has_checkpoint:
        held(f"the checkpoint {checkpoint}")
        return Attempt("resume", f"{step.name}: resumes the checkpoint {checkpoint}")
    if present:
        raise IncrementExecutionRefused(
            f"{step.name} for {store_id} finds {', '.join(map(str, present))} with no checkpoint or destination "
            f"beside it. Nothing was run, moved or deleted. {start_afresh_advice(store_id, number)}"
        )
    return Attempt("run")


def _note(message: str) -> None:
    print(f"publish-increment: {message}", file=sys.stderr)


def _set_aside(path: Path, stamp: str) -> None:
    run._set_aside(path, stamp)
    run.fsync_dir(path.parent)
    _note(f"set {path} aside, kept as {path.name}.set-aside-{stamp}*")


def _carry_out(
    attempt: Attempt, step: run.Step, store_id: str, number: int, root: Path, identity: engine.EngineIdentity,
    accepted: str, timeout: float | None, lock_fds: tuple[int, ...],
) -> run.StepResult:
    """Do what `decide_attempt` decided for `step`."""
    if attempt.action == "reuse":
        assert attempt.record is not None
        _note(f"{attempt.why}; not run again")
        names = {field.name for field in fields(run.StepResult)}
        return run.StepResult(**{key: value for key, value in attempt.record.items() if key in names})
    stamp = run.utc_stamp()
    for path in attempt.set_aside:
        _set_aside(path, stamp)
    if attempt.action == "record":
        assert attempt.record is not None
        record_p = paths.record_path(store_id, step.name, root)
        now = run.utc_timestamp()
        result = run.StepResult(
            step=step.name, store_id=store_id, exit_code=0, success=True, start_time=now, end_time=now,
            elapsed_seconds=0.0, argv=list(attempt.record["planned_argv"]), planned_argv=list(step.argv),
            inputs=[str(p) for p in step.inputs], outputs=[str(p) for p in step.outputs],
            opengwasdb_rev=identity.commit, opengwasdb_version=run.get_opengwasdb_version(
                executable=identity.executable),
            opengwasdb_executable=identity.executable, stdout="",
            stderr=(f"[ogstores] recorded on retry at {now}: its engine committed {step.outputs[0]}, started as "
                    f"{increment_start_path(store_id, number, root, str(_phase(step)))} records, and the run was "
                    "stopped before its record was written; its own exit was not seen (#647)"),
            record_path=str(record_p),
        )
        run.write_record_atomically(result.to_dict(), record_p)
        _note(attempt.why)
        return result
    start = None
    if attempt.action == "run" and _phase(step) in STARTED:
        destination = step.outputs[0]
        start = (increment_start_path(store_id, number, root, str(_phase(step))), {
            "planned_argv": list(step.argv), "destination": str(destination),
            "checkpoint": str(paths.checkpoint_beside(destination)), "accepted_content_sha256": accepted,
        })
    if attempt.why:
        _note(attempt.why)
    try:
        return run.execute_step(
            step, store_id, artifact_root=root, required_engine=identity, timeout=timeout, lock_fds=lock_fds,
            increment_resume=attempt.action == "resume", increment_start=start,
        )
    except run.StepExecutionError as exc:
        if attempt.action != "resume":
            raise
        raise run.StepExecutionError(
            f"{exc}\nThe engine did not resume the checkpoint {paths.checkpoint_beside(step.outputs[0])}; it is "
            f"kept. A build stopped outright (SIGKILL, the OOM killer, a lost host) leaves its staged release "
            "outside its checkpoint, which opengwasdb then refuses to resume. "
            f"{start_afresh_advice(store_id, number)}",
            exc.result,
        ) from exc


def attempt_leftovers(store_id: str, number: int, root: Path) -> list[Path]:
    """Everything an Increment's build, completion and check runs leave, that `--start-afresh` sets aside (#647)."""
    name = increment.directory_name(number)
    stores = paths.store_dir(store_id, root) / "increments" / name
    work = paths.work_dir(store_id, root) / "increments" / name
    candidates: list[Path] = []
    for destination in (stores / "observed.opengwasdb", stores / "completed.opengwasdb"):
        candidates += [destination, paths.checkpoint_beside(destination)]
        candidates += sorted(destination.parent.glob(f".{destination.name}.tmp.*"))
    # The derived build manifest pair goes too: a run stopped between writing the two leaves one (#647).
    candidates += [work / "analyses.tsv", work / "analyses.exclusions.json"]
    candidates += [work / "admission", work / plan.OBSERVED_VIEW_VERDICT_FILENAME]
    # This Increment's staged copy, which its splice's start record names; never another run's.
    if os.path.lexists(increment_start_path(store_id, number, root, "splice")):
        candidates.append(paths.partial_store_path(store_id, root))
    candidates += [increment_start_path(store_id, number, root, phase) for phase in STARTED]
    candidates += [paths.record_path(store_id, f"increment-{name}-{suffix}", root)
                   for suffix in ("build", "complete", "observed-view-check", "splice-plan", "splice")]
    return [path for path in candidates if os.path.lexists(path)]


def start_afresh(store_id: str, number: int | None, *, artifact_root: Path, registry_root: Path) -> int:
    """Set aside, kept, what the Increment's interrupted attempt left, so the next stage starts afresh (#647).

    The caller holds the Store's private Increment lock, so no other
    Increment run is writing these paths. Refused when the stage finished or
    a publication is pending: those are finished or recovered, not
    restarted. Returns the Increment's number.
    """
    root, registry = paths.staged_roots(artifact_root, registry_root)
    b = bundle.load(store_id, registry_root=registry)
    chosen = increment.open_increment(b) if number is None else increment.get(b, number)
    if chosen is None or not chosen.is_open:
        raise IncrementExecutionRefused(f"{store_id} has no open Increment to start afresh")
    for finished in (paths.publication_marker(store_id, root), _stage_receipt_path(store_id, chosen.number, root)):
        if os.path.lexists(finished):
            raise IncrementExecutionRefused(
                f"{finished} exists: the Increment's stage finished, or its publication is pending. "
                "Rerun without --start-afresh to finish it. Nothing was moved."
            )
    partial = paths.partial_store_path(store_id, root)
    if os.path.lexists(partial) and not os.path.lexists(increment_start_path(store_id, chosen.number, root, "splice")):
        raise IncrementExecutionRefused(
            f"{partial} exists, and no start record of this Increment's splice names it: it is another run's "
            "staged copy, which --start-afresh does not move. Nothing was moved."
        )
    stamp = run.utc_stamp()
    for path in attempt_leftovers(store_id, chosen.number, root):
        paths.require_unlinked_stage_path(path, root)
        paths.require_stage_write_path(path, root)
        _set_aside(path, stamp)
    return chosen.number


def _declared_replacements(change: increment.Increment) -> list[tuple[dict[str, str], list[str]]]:
    """Each replaced Analysis's declared row, and the build inputs its declaration names repaired."""
    _, rows = change.rows()
    by_id = {r.get("analysis_id", ""): r for r in rows}
    return [
        (by_id[analysis_id], list(entry.get("repaired") or []))
        for entry in change.replacements for analysis_id in entry.get("analysis_ids") or [] if analysis_id in by_id
    ]


def _digest_of(path: Path, algorithm: str) -> str | OSError:
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, algorithm).hexdigest()
    except OSError as exc:
        return exc


def _hashed_sources(change: increment.Increment) -> list[tuple[str, dict[str, str]]]:
    """The rows whose source staging hashes before the build, each with what it is: every one it builds."""
    replaced = {row["analysis_id"] for row, _ in _declared_replacements(change)}
    _, rows = change.rows()
    return [("replacement" if row.get("analysis_id") in replaced else "addition", row)
            for index, row in enumerate(rows) if not increment._excluded(row, index)]


def _require_declared_sources(change: increment.Increment) -> None:
    """Each hashed row's source is, at build time, the bytes its accepted row names (`checksum`).

    The engine reads `source_file` and does not hash it. A source re-acquired or
    restored at its path after acceptance would be built under the accepted
    checksum, whatever the repair named (#643). Each source is read once,
    before any step runs, on as many threads as there are files or CPUs this
    process may use (hashing releases the GIL).
    """
    rows = _hashed_sources(change)  # `bundle.check` has held each algorithm and checksum to its vocabulary
    algorithms = [row.get("checksum_algorithm") or "sha256" for _, row in rows]
    errors: list[str] = []
    digests: list[str | OSError] = []
    if rows:
        with ThreadPoolExecutor(max_workers=min(len(rows), len(os.sched_getaffinity(0)))) as pool:
            digests = list(pool.map(_digest_of, [Path(row.get("source_file", "")) for _, row in rows], algorithms))
    for (kind, row), algorithm, digest in zip(rows, algorithms, digests):
        analysis_id, path = row.get("analysis_id", ""), row.get("source_file", "")
        if isinstance(digest, OSError):
            errors.append(f"the {kind} of {analysis_id!r} declares its source {path}, which cannot be read: {digest}")
        elif digest != (row.get("checksum") or "").lower():
            errors.append(
                f"the {kind} of {analysis_id!r} declares its source {path} as {algorithm} {row.get('checksum')}, but it "
                f"hashes to {digest}: the Increment would not be built from the accepted input"
            )
    if errors:
        raise IncrementExecutionRefused("\n".join(errors))


def _same_value(held: str, declared: str) -> bool:
    if held == declared:
        return True
    blank = {"", "nan", "na"}
    if held.strip().lower() in blank and declared.strip().lower() in blank:
        return True
    try:
        return float(held) == float(declared)
    except ValueError:
        return False


def _require_built_as_declared(change: increment.Increment, staged: Path) -> None:
    """The staged Store holds each replaced Analysis once, with the scale and counts its repair declared.

    Reads the staged Store's own `analyses.tsv` once. A source repair is held
    to its bytes before the build (`_require_declared_sources`); the columns
    the Store records are held here, so the replacement in the release is the
    one the declaration reviewed (#643).
    """
    declared = _declared_replacements(change)
    if not declared:
        return
    try:
        with (staged / increment.ANALYSES_FILE).open(encoding="utf-8", newline="") as handle:
            stored = list(csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE))
    except OSError as exc:
        raise IncrementExecutionRefused(f"the staged Store's analyses.tsv cannot be read: {exc}") from exc
    by_id: dict[str, list[dict[str, str]]] = {}
    for r in stored:
        by_id.setdefault(r.get("analysis_id") or "", []).append(r)
    errors = []
    for row, repaired in declared:
        analysis_id = row.get("analysis_id", "")
        held = by_id.get(analysis_id) or []
        if len(held) != 1:
            errors.append(f"the staged Store holds {analysis_id!r} {len(held)} times, not once")
            continue
        for column in repaired:
            if column in held[0] and column in row and not _same_value(held[0][column], row[column]):
                errors.append(
                    f"the staged Store holds {analysis_id!r} with {column} {held[0][column]!r}, not the declared "
                    f"{row[column]!r}"
                )
    if errors:
        raise IncrementExecutionRefused("\n".join(errors))


def _check_axis_rows(source: dict[str, Any], candidate: dict[str, Any], report: dict[str, Any]) -> None:
    """A Dense add's lineage counts each added Analysis's rows with no place on the fixed axis."""
    if source.get("primary_layout") != "dense" or not report["added"]:
        return
    try:
        increment.increment_rows(report, candidate["provenance"]["lineage"][-1])
    except increment.IncrementError as exc:
        raise IncrementExecutionRefused(str(exc)) from exc


def _check_lineage(
    source: dict[str, Any], candidate: dict[str, Any], parent: Path, staged: Path, report: dict[str, Any],
    cpra_record: dict[str, Any] | None,
) -> None:
    expected = {
        "source": str(parent),
        "destination": str(staged),
        "source_release_id": source["release_id"],
        "source_fingerprint": source["fingerprint"],
        "release_id": candidate.get("release_id"),
        "n_analyses_after": candidate.get("n_analyses"),
        "n_analyses_before": source.get("n_analyses"),
    }
    for key, value in expected.items():
        if report.get(key) != value:
            raise IncrementExecutionRefused(f"splice report disagrees with {key} of the published or staged Store")
    for key in ("added", "dropped"):
        ids = report.get(key)
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
            raise IncrementExecutionRefused(f"splice report must name each {key} Analysis ID once")
    provenance = candidate.get("provenance")
    lineage = provenance.get("lineage") if isinstance(provenance, dict) else None
    if not lineage or not isinstance(lineage, list) or not isinstance(lineage[-1], dict):
        raise IncrementExecutionRefused("the staged Store has no splice lineage")
    for key in ("source_release_id", "source_fingerprint", "increment_release_id"):
        if key not in report or key not in lineage[-1] or lineage[-1][key] != report[key]:
            raise IncrementExecutionRefused(f"splice report disagrees with staged lineage {key}")
    _check_axis_rows(source, candidate, report)
    if cpra_record is not None:
        # Compare the exact bytes recorded by the engine that consumed them.
        # Names and counts alone cannot establish the accepted dbSNP identity.
        consumed = lineage[-1].get("cpra_reference_inputs")
        if not isinstance(consumed, dict):
            raise IncrementExecutionRefused("the CPRA splice records no consumed reference inputs")
        named = {key: value for key, value in consumed.items() if key.startswith("dbsnp/")}
        if named != cpra_record["dbsnp_inputs"]:
            raise IncrementExecutionRefused("the consumed dbSNP bytes differ from the accepted dbSNP input digests")
        if consumed.get("byte_genome") != source["provenance"]["reference_sequence"]["sha256"]:
            raise IncrementExecutionRefused("the consumed Byte Genome differs from the source reference sequence bytes")


def _parent_generation(*files: Path) -> tuple[tuple[int, int, int], ...]:
    result = []
    for file in files:
        metadata = file.stat()
        result.append((metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns))
    return tuple(result)


def _stage_receipt_path(store_id: str, number: int, root: Path) -> Path:
    return paths.work_dir(store_id, root) / "increments" / increment.directory_name(number) / "stage.json"


def _checked_stage_file(path: Path, root: Path) -> None:
    paths.require_unlinked_stage_path(path, root)
    paths.require_stage_write_path(path, root)


def _record_staged(
    staged: StagedIncrement, store_id: str, root: Path, candidate: dict[str, Any],
    parent_generation: tuple[tuple[int, int, int], ...],
) -> None:
    record = _stage_receipt_path(store_id, staged.number, root)
    splice = Path(staged.records[-1].record_path)
    for path in (record, splice):
        _checked_stage_file(path, root)
    run.write_record_atomically({
        "store_id": store_id, "number": staged.number,
        "accepted_content_sha256": staged.accepted_content_sha256,
        "splice_sha256": resources.sha256_file(splice),
        "step_records_sha256": step_records_sha256(store_id, staged.number, root),
        "parent_generation": parent_generation,
        "candidate_generation": _parent_generation(staged.candidate)[0],
        "candidate_fingerprint": candidate["fingerprint"],
    }, record)


def checked_splice_info(store_id: str, root: Path, splice: dict[str, Any]) -> dict[str, Any]:
    """Recheck the pinned runtime and active format for a private publication retry."""
    executable = splice.get("opengwasdb_executable")
    if not isinstance(executable, str) or not executable:
        raise IncrementExecutionRefused("the staged splice names no executable")
    identity = runtime.verify_runtime_for_commands(("info",), executable=executable)
    if identity.commit != splice.get("opengwasdb_rev"):
        raise IncrementExecutionRefused("the staged splice engine changed")
    candidate = paths.partial_store_path(store_id, root)
    _checked_stage_file(candidate, root)
    observed = _info(candidate, identity.executable)
    _require_active_format(store_id, observed.get("format_version"))
    return observed


def staged_record_digests(store_id: str, number: int, root: Path) -> dict[str, str] | None:
    """The Step Record digests a Stage receipt bound, or None where no Stage receipt exists."""
    record_path = _stage_receipt_path(store_id, number, root)
    if not os.path.lexists(record_path):
        return None
    _checked_stage_file(record_path, root)
    digests = (run.read_record(record_path) or {}).get("step_records_sha256")
    if not isinstance(digests, dict):
        raise IncrementExecutionRefused("the Stage receipt binds no Step Record digests")
    return digests


def completed_stage_handoff(
    store_id: str, change: increment.Increment, root: Path,
) -> tuple[str, dict[str, Any]] | None:
    """Return a completed Stage receipt and exact splice record for a publication retry."""
    candidate = paths.partial_store_path(store_id, root)
    record_path = _stage_receipt_path(store_id, change.number, root)
    if not os.path.lexists(candidate) or not os.path.lexists(record_path):
        return None
    splice_path = paths.record_path(
        store_id, f"increment-{increment.directory_name(change.number)}-splice", root,
    )
    for target in (candidate, record_path, splice_path):
        _checked_stage_file(target, root)
    receipt = run.read_record(record_path)
    acceptance = change.document.get("acceptance")
    accepted = acceptance.get("content_sha256") if isinstance(acceptance, dict) else None
    if (
        change.status != "accepted" or not isinstance(accepted, str) or receipt is None
        or receipt.get("store_id") != store_id or receipt.get("number") != change.number
        or receipt.get("accepted_content_sha256") != accepted or increment.content_sha256(change.root) != accepted
    ):
        raise IncrementExecutionRefused("the completed Stage does not match the currently accepted Bundle")
    parent = paths.store_path(store_id, root)
    registered = paths.record_path(store_id, "completion-register", root)
    if receipt.get("parent_generation") != [list(part) for part in _parent_generation(parent, registered)]:
        raise IncrementExecutionRefused("the published Store or its register changed after the completed Stage")
    splice = run.read_record(splice_path)
    if splice is None or receipt.get("splice_sha256") != resources.sha256_file(splice_path):
        raise IncrementExecutionRefused("the completed Stage names a different splice Step Record")
    if receipt.get("step_records_sha256") != step_records_sha256(store_id, change.number, root):
        raise IncrementExecutionRefused("an Increment Step Record changed after the completed Stage")
    if (
        receipt.get("candidate_generation") != list(_parent_generation(candidate)[0])
        or not isinstance(receipt.get("candidate_fingerprint"), dict)
        or checked_splice_info(store_id, root, splice).get("fingerprint") != receipt["candidate_fingerprint"]
    ):
        raise IncrementExecutionRefused("the private splice Store changed after the completed Stage")
    return accepted, splice


CPRA_FORMAT = "0.4.0"
PANEL_DIGEST = "ld-panel-digest"
#: A completion option its CPRA Increment's engine holds to the parent's Dense Completion,
#: and the key that records it there (opengwasdb `_check_increment_panel`).
_COMPLETION_SETTINGS = {"--min-cor": "min_cor", "--thresh": "pca_thresh", "--max-components": "max_components"}


def _engine_refusal(result: Any) -> str:
    lines = [line for line in (result.stderr or result.stdout or "").splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("error:")]
    return "\n".join(errors or lines[-3:]) or f"exit code {result.returncode}"


def drop_plan_argv(splice: list[str], executable: str, destination: Path) -> list[str]:
    """The splice's own `--plan` for its drops alone: its argv but `--add`, to a destination
    that does not exist. The engine plans a drop from the published Store, the declared
    inputs and the reference pair, and writes nothing (opengwasdb `splice-release --plan`)."""
    argv = list(splice)
    if "--add" in argv:
        at = argv.index("--add")
        del argv[at:at + 2]
    argv[0], argv[3] = executable, str(destination)
    return [*argv, "--plan"]


def _refuse_drop_plan(plan: IncrementPlan, executable: str) -> None:
    if not (plan.drops or plan.replaced):
        return  # the engine plans no splice without an add or a drop; an add needs the built Increment
    with tempfile.TemporaryDirectory(prefix="increment-drop-plan-") as scratch:
        argv = drop_plan_argv(plan.steps[-1].argv, executable, Path(scratch) / "planned.opengwasdb")
        result = run_engine(argv)
    if result.returncode != 0:
        raise IncrementExecutionRefused(
            f"the splice would refuse this Increment's drops, which its engine plans from the published Store "
            f"before anything is built:\n{_engine_refusal(result)}\nNothing was run, moved or written."
        )


def _option(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def _refuse_completion_inputs(complete: list[str], parent: Path, source: dict[str, Any], executable: str) -> None:
    """What a CPRA Increment's completion holds to its parent, checked before the build: the
    panel's digest and ancestry, and each setting the plan passes (opengwasdb
    `_check_increment_panel`). The Byte Genome and dbSNP pins are the splice plan's, and the
    source record's (`_bind_cpra_source`)."""
    recorded = (source.get("provenance") or {}).get("completion") or {}
    ancestry, panel, genome = (_option(complete, flag) for flag in ("--ancestry", "--ld-panel", "--byte-genome"))
    faults = []
    if ancestry != recorded.get("ancestry"):
        faults.append(f"--ancestry {ancestry} is not the parent's completion ancestry {recorded.get('ancestry')}")
    # A Dense Store is its own grid; a Hybrid's Dense Component records the settings.
    dense = recorded if source.get("primary_layout") == "dense" else (
        _info(parent / "dense", executable).get("provenance", {}).get("completion") or {})
    for flag, key in _COMPLETION_SETTINGS.items():
        given = _option(complete, flag)
        if given is not None and float(given) != dense.get(key):
            faults.append(f"{flag} {given} is not the parent's Dense Completion {key} {dense.get(key)}")
    if not faults and panel is not None and genome is not None:
        result = run_engine([executable, PANEL_DIGEST, panel, "--ancestry", str(ancestry), "--byte-genome", genome])
        digest = result.stdout.strip().splitlines()[-1] if result.returncode == 0 and result.stdout.strip() else None
        if digest is None:
            faults.append(f"the LD panel {panel} cannot be opened: {_engine_refusal(result)}")
        elif digest != recorded.get("ld_panel_digest"):
            faults.append(f"the LD panel {panel} has digest {digest}, not the parent's {recorded.get('ld_panel_digest')}")
    if faults:
        raise IncrementExecutionRefused(
            "the Increment's completion would refuse what its parent's completion recorded:\n"
            + "\n".join(faults) + "\nNothing was run, moved or written."
        )


def refuse_before_staging(plan: IncrementPlan, parent: Path, source: dict[str, Any], executable: str) -> None:
    """Refuse, before the first step, what the splice and the completion would refuse that the
    published Store, the bundle and the plan already show (#647): the engine's own drop plan,
    and the completion's inputs against the parent's."""
    _refuse_drop_plan(plan, executable)
    complete = next((step for step in plan.steps if step.argv[1] in run.INCREMENT_COMMANDS["complete"]), None)
    if complete is not None and source.get("format_version") == CPRA_FORMAT:
        _refuse_completion_inputs(complete.argv, parent, source, executable)


def _preflight(
    store_id: str, number: int | None, root: Path, registry: Path, lock: Path | None,
    build_workers: int | None = None,
) -> IncrementPreflight:
    staged_publication.refuse_leftovers(
        store_id, root, IncrementExecutionRefused, action="staging an Increment", partial_judged_by_caller=True,
    )
    if runtime.REQUIRED_FORMAT_VERSION not in {"0.3.0", "0.4.0"}:
        raise IncrementExecutionRefused("the active Stores runtime does not support staged Increment execution")
    b = bundle.load(store_id, registry_root=registry)
    if b.status != "validated":
        raise IncrementExecutionRefused(f"{store_id} must have a validated Release Bundle")
    register_path = paths.record_path(store_id, "completion-register", root)
    register_record = run.read_record(register_path)
    if register_record is None or register_record.get("success") is not True:
        raise IncrementExecutionRefused(f"{store_id} has no successful completion register record")
    parent = paths.store_path(store_id, root)
    paths.require_unlinked_stage_path(parent, root)
    generation = _parent_generation(parent, register_path)
    identity = runtime.verify_runtime_for_commands(("info", "splice-release"), lock=lock)
    source = _info(parent, identity.executable)
    _validate_source(b, source)
    initial = increment.open_increment(b) if number is None else increment.get(b, number)
    if initial is None:
        raise IncrementExecutionRefused(f"{store_id} has no single accepted Increment")
    number = initial.number
    partial = paths.partial_store_path(store_id, root)
    if os.path.lexists(partial) and os.path.lexists(_stage_receipt_path(store_id, number, root)):
        raise IncrementExecutionRefused(
            f"{partial} exists: the staged copy of Increment {increment.directory_name(number)}'s finished stage. "
            f"`pixi run publish-increment {store_id}` publishes it. Nothing was written."
        )
    if os.path.lexists(partial) and not os.path.lexists(increment_start_path(store_id, number, root, "splice")):
        raise IncrementExecutionRefused(
            f"{partial} exists: a staged copy no run is publishing, and no start record of this Increment's splice "
            f"names it. Finish or remove it before staging an Increment for {store_id} (`pixi run release "
            f"{store_id}` finishes a pending publication; a staged copy a route left is a reflink copy or the "
            "staged release itself, so look before deleting). Nothing was written."
        )
    accepted = increment.content_sha256(initial.root)
    plan = plan_increment(b, number, root, source_format=source["format_version"], build_workers=build_workers)
    cpra_record = _bind_cpra_source(_require_accepted_content(b, number, accepted), source)
    runtime.verify_runtime_for_commands(
        [*(step.argv[1] for step in plan.steps if step.argv[1] != "splice-release"),
         *(PANEL_DIGEST,) * (source["format_version"] == CPRA_FORMAT and len(plan.steps) > 1)],
        executable=identity.executable, lock=lock,
    )
    # What an interrupted build, completion or check left is judged when its step comes (`decide_attempt`).
    for output in (path for step in plan.steps if _phase(step) not in ATTEMPTED for path in step.outputs):
        if os.path.lexists(output):
            raise IncrementExecutionRefused(f"the private Increment destination {output} already exists")
    refuse_before_staging(plan, parent, source, identity.executable)
    return IncrementPreflight(b, number, plan, identity, source, cpra_record, accepted, register_record, generation)


def preflight_increment(
    store_id: str, number: int | None, *, artifact_root: Path, registry_root: Path,
    lock: Path | None = None, build_workers: int | None = None,
) -> IncrementPreflight:
    """Check staged roots and plan the same operation Stage would execute, at the run's `build_workers`."""
    paths.require_valid_store_id(store_id)
    root, registry = paths.staged_roots(artifact_root, registry_root)
    paths.require_no_serving_aliases((paths.store_dir(store_id, root), registry / store_id))
    return _preflight(store_id, number, root, registry, lock, build_workers)


def _run(
    store_id: str, number: int | None, root: Path, registry: Path, lock: Path | None,
    timeout: float | None, private: ReleaseLocks, build_workers: int | None = None,
) -> StagedIncrement:
    ready = _preflight(store_id, number, root, registry, lock, build_workers)
    number = ready.number
    accepted = ready.accepted_content_sha256
    source = ready.source
    identity = ready.engine
    parent = paths.store_path(store_id, root)
    register_path = paths.record_path(store_id, "completion-register", root)
    declared = _require_accepted_content(ready.release, number, accepted)
    _require_declared_sources(declared)
    preflight, records = _run_increment_steps(
        ready.release, root, ready.plan, identity, number=number, accepted=accepted, timeout=timeout,
        lock_fds=private.fds(),
    )
    report = _object(records[-1].stdout, records[-1].record_path)
    staged = paths.partial_store_path(store_id, root)
    _require_built_as_declared(declared, staged)
    candidate = _info(staged, identity.executable)
    _validate_source(ready.release, candidate)
    if candidate["release_id"] == source["release_id"]:
        raise IncrementExecutionRefused("the splice retained the published release ID")
    if (
        _parent_generation(parent, register_path) != ready.parent_generation
        or _info(parent, identity.executable) != source
        or run.read_record(register_path) != ready.register_record
    ):
        raise IncrementExecutionRefused("the published Store or its register record changed during the splice")
    _check_lineage(source, candidate, parent, staged, report, ready.cpra_record)
    # Check the declaration against the current bundle and the actual report.
    b = bundle.load(store_id, registry_root=registry)
    change = _require_accepted_content(b, number, accepted)
    if errors := amendment.increment_changes(b, number, root, splice_report=report):
        raise IncrementExecutionRefused("\n".join(errors))
    if missing := set(change.document.get("require_added", [])) - set(report["added"]):
        raise IncrementExecutionRefused(f"splice did not add required Analyses {sorted(missing)}")
    status, warnings = _check_verdict(b, change, report, records[-1])
    result = StagedIncrement(staged, source, preflight, records, report, status, warnings, accepted, number)
    _record_staged(result, store_id, root, candidate, ready.parent_generation)
    run.fault_boundary("increment-stage-completed")
    return result


def stage_increment(
    store_id: str, number: int | None, *, artifact_root: Path, registry_root: Path,
    lock: Path | None = None, timeout: float | None = None, held_increment_lock: ReleaseLocks | None = None,
    build_workers: int | None = None,
) -> StagedIncrement:
    """Run an accepted Increment on explicit staged roots and retain its receipt.

    The ordinary release lock is left available while the engine works. A
    separate Increment lock protects its private paths against a second
    Increment invocation. Publication still needs the shared release lock
    and durable marker. This operation leaves refused outputs and Step
    Records available for diagnosis. It never overwrites a leftover Store.
    `build_workers`, given for the run, is the Increment build's `--n-workers` (`plan_increment`);
    a resumed run may give another.
    """
    paths.require_valid_store_id(store_id)
    root, registry = paths.staged_roots(artifact_root, registry_root)
    if held_increment_lock is not None:
        if (held_increment_lock.root != paths.increment_locks_root(root) or not held_increment_lock.staged
                or not held_increment_lock.holds(store_id)):
            raise IncrementExecutionRefused("the caller does not hold this Store's staged Increment lock")
        return _run(store_id, number, root, registry, lock, timeout, held_increment_lock, build_workers)
    with increment_lock(store_id, root, registry) as private:
        return _run(store_id, number, root, registry, lock, timeout, private, build_workers)


@contextmanager
def increment_lock(store_id: str, root: Path, registry: Path) -> Iterator[ReleaseLocks]:
    """Reserve the private Stage and publication destinations across the full invocation."""
    locks_root = paths.increment_locks_root(root)
    locks = ReleaseLocks(locks_root, staged=True)
    lock_path = paths.release_lock_path(store_id, locks_root)
    paths.require_no_serving_aliases((paths.store_dir(store_id, root), registry / store_id, lock_path))
    _checked_stage_file(lock_path, root)
    locks.acquire(store_id)
    try:
        yield locks
    finally:
        locks.release(store_id)
