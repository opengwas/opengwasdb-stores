"""Prepare and prove an accepted Increment beside its published Store (ADR 0045 §6)."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterator

from ogstores import amendment, bundle, engine, increment, manifest, paths, register, resources, run, runtime, staged_publication
from ogstores.increment_recovery import step_records_sha256
from ogstores.increment_plan import IncrementPlan, plan_increment
from ogstores.release import ReleaseLocks
from ogstores.source_record import cpra_naming_identity
from ogstores.store_info import run_engine_json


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
        "primary_layout": "hybrid",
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
                raise IncrementExecutionRefused("the private Increment build manifest or exclusions changed")
            manifest.materialise_build_manifest(plan.source_manifest, plan.build_manifest, plan.build_exclusions)

    def execute(step: run.Step) -> run.StepResult:
        _require_accepted_content(b, number, accepted)
        paths.require_no_serving_aliases((paths.store_dir(b.store_id, root),))
        return run.execute_step(
            step, b.store_id, artifact_root=root, required_engine=identity, timeout=timeout, lock_fds=lock_fds,
        )

    records = []
    for step in plan.steps[:-1]:
        record = execute(step)
        if step.argv[1] == "check-observed-view":
            verdict = _object(step.outputs[0].read_text(encoding="utf-8"), str(step.outputs[0]))
            if verdict.get("passed") is not True:
                raise IncrementExecutionRefused(f"{step.outputs[0]} did not record a passing Observed View")
        records.append(record)
    splice = plan.steps[-1]
    preflight = execute(replace(splice, name=f"{splice.name}-plan", argv=plan.splice_plan_argv, outputs=[]))
    _object(preflight.stdout, preflight.record_path)
    records.append(execute(splice))
    return preflight, tuple(records)


def _declared_replacements(change: increment.Increment) -> list[tuple[dict[str, str], list[str]]]:
    """Each replaced Analysis's declared row, and the build inputs its declaration names repaired."""
    _, rows = change.rows()
    by_id = {r.get("analysis_id", ""): r for r in rows}
    return [
        (by_id[analysis_id], list(entry.get("repaired") or []))
        for entry in change.replacements for analysis_id in entry.get("analysis_ids") or [] if analysis_id in by_id
    ]


def _sha256_of(path: Path) -> str | OSError:
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        return exc


def _hashed_sources(change: increment.Increment) -> list[tuple[str, dict[str, str]]]:
    """The rows whose source staging hashes before the build, each with what it is: every replacement's."""
    return [("replacement", row) for row, _ in _declared_replacements(change)]


def _require_declared_sources(change: increment.Increment) -> None:
    """Each hashed row's source is, at build time, the bytes its accepted row names (`checksum`).

    The engine reads `source_file` and does not hash it. A source re-acquired or
    restored at its path after acceptance would be built under the accepted
    checksum, whatever the repair named (#643). Each source is read once,
    before any step runs, on as many threads as there are files or CPUs this
    process may use (hashing releases the GIL).
    """
    rows = _hashed_sources(change)
    errors = [
        f"the {kind} of {row.get('analysis_id')!r} declares a {row.get('checksum_algorithm')!r} checksum, "
        "and only sha256 is checked"
        for kind, row in rows if (row.get("checksum_algorithm") or "sha256") != "sha256"
    ]
    rows = [(kind, row) for kind, row in rows if (row.get("checksum_algorithm") or "sha256") == "sha256"]
    digests: list[str | OSError] = []
    if rows:
        with ThreadPoolExecutor(max_workers=min(len(rows), len(os.sched_getaffinity(0)))) as pool:
            digests = list(pool.map(_sha256_of, [Path(row.get("source_file", "")) for _, row in rows]))
    for (kind, row), digest in zip(rows, digests):
        analysis_id, path = row.get("analysis_id", ""), row.get("source_file", "")
        if isinstance(digest, OSError):
            errors.append(f"the {kind} of {analysis_id!r} declares its source {path}, which cannot be read: {digest}")
        elif digest != row.get("checksum"):
            errors.append(
                f"the {kind} of {analysis_id!r} declares its source {path} as sha256 {row.get('checksum')}, but it "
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


def _preflight(
    store_id: str, number: int | None, root: Path, registry: Path, lock: Path | None,
) -> IncrementPreflight:
    staged_publication.refuse_leftovers(
        store_id, root, IncrementExecutionRefused, action="staging an Increment",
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
    accepted = increment.content_sha256(initial.root)
    plan = plan_increment(b, number, root, source_format=source["format_version"])
    cpra_record = _bind_cpra_source(_require_accepted_content(b, number, accepted), source)
    runtime.verify_runtime_for_commands(
        (step.argv[1] for step in plan.steps if step.argv[1] != "splice-release"),
        executable=identity.executable, lock=lock,
    )
    for output in (path for step in plan.steps for path in step.outputs):
        if os.path.lexists(output):
            raise IncrementExecutionRefused(f"the private Increment destination {output} already exists")
    return IncrementPreflight(b, number, plan, identity, source, cpra_record, accepted, register_record, generation)


def preflight_increment(
    store_id: str, number: int | None, *, artifact_root: Path, registry_root: Path,
    lock: Path | None = None,
) -> IncrementPreflight:
    """Check staged roots and plan the same operation Stage would execute."""
    paths.require_valid_store_id(store_id)
    root, registry = paths.staged_roots(artifact_root, registry_root)
    paths.require_no_serving_aliases((paths.store_dir(store_id, root), registry / store_id))
    return _preflight(store_id, number, root, registry, lock)


def _run(
    store_id: str, number: int | None, root: Path, registry: Path, lock: Path | None,
    timeout: float | None, private: ReleaseLocks,
) -> StagedIncrement:
    ready = _preflight(store_id, number, root, registry, lock)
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
) -> StagedIncrement:
    """Run an accepted Increment on explicit staged roots and retain its receipt.

    The ordinary release lock is left available while the engine works. A
    separate Increment lock protects its private paths against a second
    Increment invocation. Publication still needs the shared release lock
    and durable marker. This operation leaves refused outputs and Step
    Records available for diagnosis. It never overwrites a leftover Store.
    """
    paths.require_valid_store_id(store_id)
    root, registry = paths.staged_roots(artifact_root, registry_root)
    if held_increment_lock is not None:
        if (held_increment_lock.root != paths.increment_locks_root(root) or not held_increment_lock.staged
                or not held_increment_lock.holds(store_id)):
            raise IncrementExecutionRefused("the caller does not hold this Store's staged Increment lock")
        return _run(store_id, number, root, registry, lock, timeout, held_increment_lock)
    with increment_lock(store_id, root, registry) as private:
        return _run(store_id, number, root, registry, lock, timeout, private)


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
