"""Release registration: assemble validation.yaml, verify planned vs executed argv, and finalize release.

Governed by ADR 0022 (flat opaque store IDs) and ADR 0023 (the seam is a command line).

Responsibilities:
1. Assembles `validation.yaml` and `records/register.json` from step records.
2. Compares each record's executed argv against `plan(bundle)`'s planned argv and fails
   on drift, naming the exact difference.
   - Staging normalization applies: executed argv contains `store.opengwasdb.partial` where
     planned argv contains `store.opengwasdb`.
   - Legitimate divergence: `complete-dense-resume` substituted for a planned `complete-dense`,
     or `complete-hybrid-resume` for a planned `complete-hybrid` (#627)
     is accepted and recorded as `resumed: true` in `validation.yaml`. So is a planned
     `build-hybrid` with `--resume` added, which its `build` record alone shows.
3. Harvests observed measurements from step records:
   `format_version`, `n_variants`, `n_analyses`, `n_associations`,
   `association_coverage`, `reference_assembly`, `store_bytes` (a stat of the
   published Store's files, #502), `has_hm3` and `has_rho` (the publishing
   phase's steps that ran), `n_top_hits` (null until opengwasdb#488),
   `build_elapsed_s`, `completion_state`, and `validate_status`, plus the
   `rsid_conflicts` counts a Hybrid build reports (#225) when it reports them,
   which a completion phase carries from the build phase that reported them.
   `n_associations`, `association_coverage` and `reference_assembly` are the
   producing step's reported values or None: matrix cells are never reported
   as associations, and an unreported key is recorded absent rather than
   derived (#322). A reported `association_coverage` must be the release's own
   declaration in `release.yaml`, which is the value the builder was given:
   a mismatch is refused, naming both (#341).
   The verdict, `checks`, `warnings` and `errors` are this run's alone: they come
   from `opengwasdb validate --format json`, and nothing is carried from the
   Validation Record being replaced (#195). A candidate's Phase B evidence is
   kept apart, in a dated `acceptance` block that feeds none of them.
4. Atomic write: `validation.yaml` is written atomically only by `register`, so failed
   runs leave any previous `validation.yaml` intact.
5. Strict seam compliance: `register` opens NO Store and re-runs NO validation (ADR 0023).
6. Atomic publication: invokes `run.publish_store()` upon successful registration.

See docs/spec/store-release-workflow.md and ADRs 0022, 0023.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import yaml

from ogstores import bundle, engine, paths, release_identity, run
from ogstores.audit_indexed_subsets import DEFAULT_SUBSET_NAME
from ogstores.bundle import Bundle, indexed_subset_step_name
from ogstores.plan import (
    BUILD_PHASE,
    COMPLETION_PHASE,
    OBSERVED_VIEW_CHECK_STEP,
    REGISTER_STEPS,
    Step,
    completion_step_name,
    plan,
    planned_before_admission_record,
)
from ogstores.store_info import store_info
from ogstores.store_size import store_size_on_disk

# The Validation Record shape `register` writes. Every record it writes carries
# every `OBSERVED_FIELDS` and `BUILD_ENVIRONMENT_FIELDS` key, with a measurement
# it could not harvest recorded as None rather than omitted, defaulted or
# guessed (issues #122, #135). The `validation-record` tests assert both the
# committed records and the `register` output against these tuples and against
# `VALIDATOR_NAME`, so the format documented in `docs/release-metadata-schema.md`
# and the format produced here cannot drift apart.
VALIDATOR_NAME = bundle.STORE_VALIDATOR_NAME
OBSERVED_FIELDS: tuple[str, ...] = (
    "format_version",
    "n_analyses",
    "n_variants",
    "n_associations",
    # What associations the Store is expected to hold and the assembly its
    # coordinates are on. Both are recorded as opengwasdb reports them (for
    # coverage, `full` or `cis_and_signals`), only ever the producing step's
    # report, never read from the Store or its `manifest.json` (ADR 0023, #322).
    "association_coverage",
    "reference_assembly",
    # The published Store's size on disk, summed from a filesystem stat of its
    # files at registration: a stat is not a Store read (ADR 0023, #502).
    "store_bytes",
    # What the Build Recipe built into the published Store, from the steps of
    # the publishing phase that ran and succeeded, never from the Store (#502).
    "has_hm3",
    "has_rho",
    # Whether the phase's `clump` step ran and succeeded (null when the recipe plans
    # none), and the counts that step printed: null unless it ran (#526).
    "has_clumps",
    "n_loci_5e8",
    "n_unclumped_5e8",
    # Top-hit counts keyed by threshold: null when `post.top_hits` is false, and
    # null until opengwas/opengwasdb#488 reports them, since no step prints them.
    "n_top_hits",
    "build_elapsed_s",
    "validate_status",
    # The completion state of the Store this publication published (#307,
    # ADR 0037). It follows the phase, not the bundle's declaration: the build
    # phase of a single-id release publishes an Observed-Only Store. Records
    # written before #307 do not carry it and are not migrated; the master list
    # reports their bundle's declared state instead.
    "completion_state",
    # The `release_id` of the Store this publication published: the identity
    # `release_identity` allocated and `plan` passed as `--release-id`, which
    # the argv drift check holds the executed step to. A later publication
    # may never claim it for other content (#627). Records written before
    # #627 do not carry it; `release_identity.served` implies theirs.
    "release_id",
)
BUILD_ENVIRONMENT_FIELDS: tuple[str, ...] = (
    "opengwasdb_version",
    "opengwasdb_commit",
    "python_version",
    "platform",
    # Every engine the phase's steps ran, with the steps each ran (#410). The
    # two `opengwasdb_*` fields above keep naming the engine that wrote the
    # Store. Records written before #410 do not carry it and are not migrated.
    "engines",
)
# The keys of the `rsid_conflicts` block a Hybrid build reports and `register`
# copies into the Validation Record (#225): the policy it built under, how many
# routing keys its sources named differently, and how many variants that left
# unnamed. The build's `sample` is left in the step record.
RSID_CONFLICT_FIELDS: tuple[str, ...] = ("policy", "n_keys", "n_variants")


class RegisterError(RuntimeError):
    """Base error for release registration failures."""

    pass


class MissingRecordError(RegisterError, FileNotFoundError):
    """Raised when an expected Step execution record is missing."""

    pass


class StepFailedError(RegisterError):
    """Raised when a Step execution record reports failure."""

    pass


class ArgvDriftError(RegisterError, ValueError):
    """Raised when an executed argv drifted from the planned argv."""

    pass


class ValidateVerdictError(RegisterError, ValueError):
    """Raised when the validate step's record carries no `--format json` verdict."""

    pass


class ObservedMeasurementError(RegisterError, ValueError):
    """Raised when a producing step's stdout JSON carries a malformed observed measurement."""

    pass


class AssociationCoverageMismatchError(RegisterError, ValueError):
    """Raised when a producing step reports a coverage the release does not declare (#341)."""

    pass


class ObservedViewCheckError(RegisterError):
    """Raised when a completion phase's Observed-View Check record does not show a pass."""

    pass


class PublicationError(RegisterError):
    """Raised when a pending publication's state matches no step of its transaction."""

    pass


class CorrectionPendingError(PublicationError):
    """A corrected rebuild's interrupted publication, met by a route that may not finish it (#627)."""


def normalize_executed_argv_for_staging(
    argv: list[str],
    store_id: str,
    artifact_root: Path | str = paths.DEFAULT_ARTIFACT_ROOT,
) -> list[str]:
    """Normalize executed argv by replacing store.opengwasdb.partial with store.opengwasdb."""
    partial_token = str(paths.partial_store_path(store_id, root=artifact_root))
    target_token = str(paths.store_path(store_id, root=artifact_root))
    normalized: list[str] = []
    for token in argv:
        if token == partial_token:
            normalized.append(target_token)
        elif partial_token in token:
            normalized.append(token.replace(partial_token, target_token))
        elif "store.opengwasdb.partial" in token:
            normalized.append(token.replace("store.opengwasdb.partial", "store.opengwasdb"))
        else:
            normalized.append(token)
    return normalized


def normalize_executed_argv_for_variant_reference(
    argv: list[str], planned_step: Step,
) -> list[str]:
    """Normalize a variant-reference step's staged `--output-path` back to its destination.

    The executor writes the artifact to a staged sibling and renames it into
    place, so its record carries the staged path while the planned argv names
    the declared destination. Everything else about the argv must match exactly.
    """
    if planned_step.name != run.VARIANT_REFERENCE_STEP or not planned_step.outputs:
        return list(argv)
    target = str(planned_step.outputs[0])
    staged = str(run.variant_reference_partial_path(planned_step.outputs[0]))
    return [token.replace(staged, target) if staged in token else token for token in argv]


def check_argv_drift(
    planned_step: Step,
    executed_record: dict[str, Any],
    store_id: str,
    artifact_root: Path | str = paths.DEFAULT_ARTIFACT_ROOT,
) -> tuple[bool, bool]:
    """Compare planned argv against executed argv, allowing a completion's resume substitution.

    Returns:
        tuple[is_match, is_resumed]
    Raises:
        ArgvDriftError: If executed argv drifted from planned argv.
    """
    planned_argv = list(planned_step.argv)
    executed_argv = list(executed_record.get("argv") or [])

    # Legitimate divergence check: a completion's resume command for the planned
    # command (complete-dense-resume, or complete-hybrid-resume, #627)
    if (
        planned_step.name == "complete"
        and len(planned_argv) > 1
        and planned_argv[1] in release_identity.RESUMED_COMPLETIONS
        and len(executed_argv) > 1
        and executed_argv[1] == release_identity.RESUMED_COMPLETIONS[planned_argv[1]]
    ):
        return True, True

    # A completion-phase step names the published Store it reads with the same
    # canonical token as its staged destination (ADR 0037). Only the
    # destination may be staged: normalising every `.partial` token back
    # would pass a step that read its own staged Store.
    published = planned_step.published_store_arg
    if published is not None and executed_argv[published:published + 1] != planned_argv[published:published + 1]:
        executed_token = executed_argv[published] if published < len(executed_argv) else None
        raise ArgvDriftError(
            f"Step {planned_step.name!r} for {store_id} must read the published Store "
            f"{planned_argv[published]!r} as argument {published}, but executed {executed_token!r}.\n"
            f"  Planned:  {' '.join(planned_argv)}\n"
            f"  Executed: {' '.join(executed_argv)}"
        )

    norm_executed = normalize_executed_argv_for_staging(
        executed_argv,
        store_id,
        artifact_root=artifact_root,
    )
    norm_executed = normalize_executed_argv_for_variant_reference(
        norm_executed, planned_step
    )

    # A Hybrid build continued from its checkpoint ran the planned command and this flag,
    # under which the engine refuses any parameter that differs from the first run's.
    if planned_step.name == "build" and planned_argv[1:2] == ["build-hybrid"] and norm_executed == [
            *planned_argv, run.CONTINUE_BUILD]:
        return True, False

    # A `build` record written before #428 names no Admission record; the plan
    # differs from it by the composed pair alone, which changes no Store data
    # (ADR 0037, amended by #428). Any other difference is still drift.
    legacy = planned_before_admission_record(planned_argv, store_id, artifact_root)
    if norm_executed != planned_argv and norm_executed != legacy:
        planned_str = " ".join(planned_argv)
        executed_str = " ".join(executed_argv)
        norm_str = " ".join(norm_executed)
        raise ArgvDriftError(
            f"Step {planned_step.name!r} for {store_id} executed argv drifted from planned argv.\n"
            f"  Planned:  {planned_str}\n"
            f"  Executed: {executed_str}\n"
            f"  Normalized: {norm_str}"
        )

    return True, False


def _extract_json_from_text(text: str) -> dict[str, Any] | None:
    """Extract a JSON dictionary from lines of stdout/stderr if present."""
    if not text:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return None


# The object `opengwasdb validate --format json` prints:
# {"ok": bool, "errors": [str], "warnings": [str]}, with ok == (not errors), and
# exit 1 exactly when not ok (opengwasdb#175; cli/main.py validate_command).
VALIDATE_JSON_KEYS: frozenset[str] = frozenset({"ok", "errors", "warnings"})
# From opengwasdb v0.6.0 it also prints `findings`, one object per record of the
# run -- each error, warning and skipped rule -- from which `errors` and
# `warnings` are projected (opengwas/opengwasdb#378, its ADR 0074). Both shapes
# are read: the three keys are what every engine before v0.6.0 wrote, and the
# records of published Stores carry them.
VALIDATE_FINDINGS_KEY: str = "findings"
VALIDATE_FINDING_KEYS: frozenset[str] = frozenset({"rule", "severity", "target", "message"})
VALIDATE_FINDING_SEVERITIES: frozenset[str] = frozenset({"error", "warning", "skip"})


def _check_validate_findings(findings: Any, errors: list[str], warnings: list[str]) -> str | None:
    """Why `findings` is not what `validate --format json` prints beside `errors` and `warnings`.

    Every item is exactly `{rule, severity, target, message}`, all strings, with a
    known severity and a non-empty rule and target (the engine never writes a
    null). The CLI builds the three lists from one record list, so `errors` and
    `warnings` must be exactly the error and warning messages, in order; a skip
    is in neither. Returns None when all of that holds.
    """
    if not isinstance(findings, list):
        return f"`findings` is {findings!r}, not a list"
    for index, item in enumerate(findings):
        if not isinstance(item, dict) or set(item) != VALIDATE_FINDING_KEYS:
            return f"`findings[{index}]` is {item!r}, not an object of exactly {sorted(VALIDATE_FINDING_KEYS)}"
        if not all(isinstance(value, str) for value in item.values()):
            return f"`findings[{index}]` is {item!r}; each of its values must be a string"
        if item["severity"] not in VALIDATE_FINDING_SEVERITIES:
            return f"`findings[{index}]` has severity {item['severity']!r}, not one of {sorted(VALIDATE_FINDING_SEVERITIES)}"
        if not item["rule"] or not item["target"]:
            return f"`findings[{index}]` is {item!r}; its rule and target must be non-empty"
    for name, severity, printed in (("errors", "error", errors), ("warnings", "warning", warnings)):
        projected = [item["message"] for item in findings if item["severity"] == severity]
        if printed != projected:
            return (
                f"`{name}` is {printed!r}, but the {severity} findings say {projected!r}; "
                "the CLI prints both from one record list"
            )
    return None


def validate_verdict(validate_record: dict[str, Any] | None) -> tuple[str, list[str], list[str]]:
    """This run's validate verdict, warnings and errors, read from `--format json`.

    The record's stdout must be exactly the one JSON object the CLI prints,
    `{"ok", "errors", "warnings"}` or, from opengwasdb v0.6.0, those and
    `findings`, with nothing before or after it, no other key, a boolean `ok`,
    and lists of strings. A `findings` list must hold the CLI's records and
    project to exactly `errors` and `warnings` (`_check_validate_findings`).
    It must also agree with itself and with the step: `ok` is true exactly
    when `errors` is empty, and the step, whose `exit_code` must be an int and
    `success` a bool, exited 0 and succeeded exactly when `ok` (#195). Then the
    verdict is `failed` when not ok, `passed_with_warnings` when it reported a
    warning, and `passed` otherwise; a skipped rule is reported in `findings`
    and moves no verdict. A plan without a validate step has no verdict, so it
    is `not_run` rather than an assumed pass.

    Anything else is refused with `ValidateVerdictError`, never coerced or
    searched for the word "warning": a record the pinned CLI could not have
    written would otherwise become a wrong answer that looks like a right one.
    """
    if validate_record is None:
        return "not_run", [], []
    where = validate_record.get("record_path") or "records/validate.json"

    def refuse(reason: str) -> ValidateVerdictError:
        return ValidateVerdictError(
            f"The validate record {where} does not carry the verdict `opengwasdb validate "
            f"--format json` prints: {reason}"
        )

    stdout = validate_record.get("stdout")
    if not isinstance(stdout, str):
        raise refuse("its stdout is not text")
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise refuse(f"its stdout is not exactly one JSON object ({exc.msg})") from exc
    if not isinstance(payload, dict):
        raise refuse(f"its stdout is a JSON {type(payload).__name__}, not an object")
    if set(payload) not in (VALIDATE_JSON_KEYS, VALIDATE_JSON_KEYS | {VALIDATE_FINDINGS_KEY}):
        raise refuse(
            f"expected exactly the keys {sorted(VALIDATE_JSON_KEYS)}, or those and "
            f"{VALIDATE_FINDINGS_KEY!r}, got {sorted(payload)}"
        )
    ok, errors, warnings = payload["ok"], payload["errors"], payload["warnings"]
    if not isinstance(ok, bool):
        raise refuse(f"`ok` is {ok!r}, not a boolean")
    for name, items in (("errors", errors), ("warnings", warnings)):
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise refuse(f"`{name}` is {items!r}, not a list of strings")
    if VALIDATE_FINDINGS_KEY in payload:
        reason = _check_validate_findings(payload[VALIDATE_FINDINGS_KEY], errors, warnings)
        if reason is not None:
            raise refuse(reason)
    if ok != (not errors):
        raise refuse(f"`ok` is {ok} with {len(errors)} error(s); the CLI sets ok exactly when there are none")
    # The record's own fields must have the exact types run.py writes: an int
    # exit code (bool and float compare equal to 0 and 1, so they are refused by
    # type, not value) and a bool success.
    exit_code, success = validate_record.get("exit_code"), validate_record.get("success")
    if type(exit_code) is not int:
        raise refuse(f"its exit_code is {exit_code!r}, not an int")
    if type(success) is not bool:
        raise refuse(f"its success is {success!r}, not a bool")
    expected_exit = 0 if ok else 1
    if exit_code != expected_exit or success is not ok:
        raise refuse(
            f"`ok: {str(ok).lower()}` means exit code {expected_exit} and success {ok}, "
            f"but the record has exit code {exit_code!r} and success {success!r}"
        )
    if not ok:
        return "failed", warnings, errors
    if warnings:
        return "passed_with_warnings", warnings, errors
    return "passed", warnings, errors


def require_passing_observed_view_check(
    store_id: str, check_record: dict[str, Any] | None, record_p: Path
) -> None:
    """Refuse a completion phase whose Observed-View Check record shows no pass (ADR 0037, #309).

    The completion phase deletes the Store it replaces, so it goes ahead only
    on a pass its record shows, beside the requirement that every planned
    step succeeded. The verdict is the first JSON object on the record's
    stdout, as `opengwasdb check-observed-view` prints it
    (`run.first_json_object`). No record, stdout that does not start with an
    object, and any `passed` but `true` are each refused.
    """

    def refuse(reason: str) -> ObservedViewCheckError:
        return ObservedViewCheckError(
            f"Cannot register the completion phase of {store_id}: the Observed-View Check record "
            f"{record_p} {reason}. Nothing was changed; the published Store stands."
        )

    if check_record is None:
        raise refuse("is missing")
    stdout = check_record.get("stdout")
    try:
        verdict = run.first_json_object(stdout if isinstance(stdout, str) else "")
    except ValueError as exc:
        raise refuse(f"holds no verdict on its stdout ({exc})") from exc
    if "passed" not in verdict:
        raise refuse("has a verdict with no `passed`")
    if verdict["passed"] is not True:
        failures = verdict.get("failures")
        raise refuse(f"does not show a pass: passed: {json.dumps(verdict['passed'])} (failures: {failures!r})")


def committed_revision(path: Path | str) -> str | None:
    """The commit `path` was last changed in, or None when the file is not that commit's.

    None covers a path outside a git repository, an untracked file, and a file
    modified (staged or not) since its last commit: in each case no commit
    describes what is on disk. The workflow calls this before `register_release`,
    which itself spawns no subprocess (ADR 0023).
    """
    record_p = Path(path)
    if not record_p.is_file():
        return None

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(record_p.parent), *args, "--", record_p.name],
            capture_output=True,
            text=True,
        )

    try:
        if git("ls-files", "--error-unmatch").returncode != 0:
            return None
        if git("diff", "--quiet", "HEAD").returncode != 0:
            return None
        log = git("log", "-1", "--format=%H")
    except OSError:
        return None
    revision = log.stdout.strip()
    return revision if log.returncode == 0 and run.is_exact_commit_hash(revision) else None


# What a candidate record says about the generator's own run rather than about
# the bundle it accepted. The new record states each of these for this run, so
# a candidate's copy is not acceptance evidence; its `validated_at` dates the
# block as `recorded_at` instead.
_CANDIDATE_RUN_FIELDS: frozenset[str] = frozenset(
    {"status", "validated_at", "validator", "build_environment", "observed", "errors"}
)


def _resolver_engine(build_environment: Any) -> dict[str, Any] | None:
    """The engine a candidate's Analyses were resolved with, from its `build_environment`.

    A candidate record's `build_environment` is the resolver's own identity
    (Manifest Generation writes the commit its `index.json` names). It survives
    acceptance as `resolver_engine` so a build can say when it ran another
    engine (#253); a record naming no commit gives none rather than a guess.
    """
    if not isinstance(build_environment, Mapping):
        return None
    commit = build_environment.get("opengwasdb_commit")
    if not engine.is_exact_commit_hash(commit):
        return None
    return {"opengwasdb_commit": commit, "opengwasdb_version": build_environment.get("opengwasdb_version")}


def resolver_mismatch(acceptance: Mapping[str, Any] | None, ran: engine.EngineIdentity) -> str | None:
    """A warning when the phase ran another engine than resolved its Analyses, else None."""
    resolver = acceptance.get("resolver_engine") if isinstance(acceptance, Mapping) else None
    if not isinstance(resolver, Mapping) or not ran.is_provable():
        return None
    if resolver.get("opengwasdb_commit") == ran.commit:
        return None
    return (
        f"built with opengwasdb {ran.version} ({ran.commit}), but its Analyses were resolved "
        f"with opengwasdb {resolver.get('opengwasdb_version')} ({resolver.get('opengwasdb_commit')}); "
        "regenerate the candidate under this engine if the resolver changed between them"
    )


def acceptance_evidence(
    previous: Mapping[str, Any] | None, *, commit: str | None = None
) -> dict[str, Any] | None:
    """The acceptance evidence a new Validation Record keeps, apart from its findings.

    A candidate record, one a Manifest Generator wrote rather than `register`,
    gives every block it holds verbatim, its `checks`, `warnings` and `reports`
    and whatever evidence its generator records, except the fields that describe
    the generator's own run (`_CANDIDATE_RUN_FIELDS`). The block is dated by the
    candidate's own `validated_at` and tied to `commit`, the commit it came from
    (#195). `register` names no generator's evidence, so a new kind is carried
    without changing it (#250). A `register`-written record passes on the
    `acceptance` block it already carries, because the accepted bundle it
    describes has not changed. A `register`-shape record without one (the
    records #135 migrated) mixes Phase B evidence with an earlier build's
    findings, so nothing is extracted from it.

    The block never feeds the record's `status`, `checks.store`, `warnings`
    or `errors`. A candidate block named `recorded_at` or `commit` is refused
    rather than allowed to overwrite the dating.
    """
    if not isinstance(previous, Mapping):
        return None
    validator = previous.get("validator")
    written_by = validator.get("name") if isinstance(validator, Mapping) else None
    if written_by != VALIDATOR_NAME:
        evidence = {
            key: copy.deepcopy(value)
            for key, value in previous.items()
            if key not in _CANDIDATE_RUN_FIELDS
        }
        dating = {"recorded_at": previous.get("validated_at"), "commit": commit}
        resolver = _resolver_engine(previous.get("build_environment"))
        if resolver is not None:
            dating["resolver_engine"] = resolver
        clash = sorted(dating.keys() & evidence.keys())
        if clash:
            raise RegisterError(
                f"candidate validation.yaml has block(s) named {', '.join(clash)}, which "
                "the acceptance block uses to date the evidence and name its commit"
            )
        return {**dating, **evidence}
    carried = previous.get("acceptance")
    return copy.deepcopy(dict(carried)) if isinstance(carried, Mapping) else None


def phase_validate_step(planned_steps: list[Step]) -> str:
    """The name of the validate step whose verdict a phase's Validation Record carries."""
    if planned_steps and planned_steps[0].phase == COMPLETION_PHASE:
        return completion_step_name("validate")
    return "validate"


def published_completion_state(bundle_obj: Bundle, phase: str) -> str:
    """The completion state of the Store a phase's publication publishes (#307, ADR 0037).

    The phase being published, never the bundle's declaration: under single-id
    completion a bundle declares `reference_completed` while its build phase
    publishes the Observed-Only Store, which is what users can query until the
    swap. A build phase publishes an Observed-Only Store by definition; a
    completion phase publishes a completed one; a two-id child's single phase
    is planned as a completion and publishes a completed Store (ADR 0007), so
    it reports the declaration the planner already acted on. This reads the
    plan and the bundle, never a Store (ADR 0023).
    """
    if phase == COMPLETION_PHASE:
        return "reference_completed"
    if bundle_obj.completes_own_store:
        return "observed_only"
    return bundle_obj.completion_state or ""


def _reported_rsid_conflicts(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The rsid-conflict counts one step record reports, or None when it reports no block (#225).

    A Hybrid build at the pinned runtime always reports `rsid_conflicts`
    (opengwas/opengwasdb#306), with a count of `0` when its harvest disputed
    nothing and `null` when it compared no names across sources. A record with
    no such block was written by a builder that reports none -- one older than
    the option, or a non-Hybrid one -- and nothing is invented for it. Only the
    counts and the policy are a measurement; the sample names individual
    variants and stays in the step record.
    """
    stdout_json = _extract_json_from_text(record.get("stdout", ""))
    if not stdout_json:
        return None
    reported = stdout_json.get("rsid_conflicts")
    if not isinstance(reported, Mapping):
        return None
    return {key: reported.get(key) for key in RSID_CONFLICT_FIELDS}


def _reported_count(
    payload: dict[str, Any], key: str, step_name: str, where: str, *, nullable: bool = False
) -> int | None:
    """The step's reported count `key`, or None when the step printed no such key.

    A present value must be a non-negative integer that is not a bool: a string,
    float, list, negative or boolean is malformed, and recording it as None
    would present "opengwasdb reported something else" as "opengwasdb reported
    nothing" (#322). A JSON null is malformed too, unless the caller says the
    engine prints it for a count it did not compute (`nullable`): `clump` does
    when it clumped nothing (#526).
    """
    if key not in payload:
        return None
    value = payload[key]
    if value is None and nullable:
        return None
    if type(value) is not int or value < 0:
        raise ObservedMeasurementError(
            f"The {step_name} step's record {where} carries {key}={value!r} in its "
            "stdout JSON; opengwasdb reports it as a non-negative integer, so register "
            "refuses rather than recording null for a value that was present (#322)"
        )
    return value


def _reported_association_count(
    payload: dict[str, Any], step_name: str, where: str
) -> int | None:
    """The step's reported `n_associations`, or None when the step printed no such key."""
    return _reported_count(payload, "n_associations", step_name, where)


def _reported_observed_text(
    payload: dict[str, Any], key: str, step_name: str, where: str
) -> str | None:
    """The step's reported string for `key`, or None when the step printed no such key.

    A present value must be a non-empty string: an empty, blank or non-string
    value is malformed, and recording it as None would present "opengwasdb
    reported something else" as "opengwasdb reported nothing" (#322).
    """
    if key not in payload:
        return None
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ObservedMeasurementError(
            f"The {step_name} step's record {where} carries {key}={value!r} in its stdout "
            "JSON; opengwasdb reports it as a non-empty string, so register refuses rather "
            "than recording null or the value for something that was present (#322)"
        )
    return value


def require_declared_association_coverage(
    reported: str | None, bundle_obj: Bundle, producing_step: str, where: str
) -> None:
    """Refuse a producing step whose reported coverage is not the one the release declares.

    The declaration in `release.yaml` is what the builder was given
    (`--association-coverage`, ADR 0040), so a Store built at another coverage
    is not the Store the release describes, however well it validates (#341).
    Both values are named, because the useful question is which of the two is
    wrong. A step that reported nothing is an opengwasdb whose stdout carried no
    such key: that records `null`, as it always has (#322), rather than a
    refusal the older runtime could never satisfy.
    """
    if reported is None:
        return
    declared = bundle_obj.association_coverage
    if reported != declared:
        raise AssociationCoverageMismatchError(
            f"The {producing_step} step's record {where} reports association_coverage "
            f"{reported!r}, but release.yaml declares {declared!r} for "
            f"{bundle_obj.store_id}. The builder was given the declared value, so the "
            "Store it wrote is not the release this bundle describes: nothing was "
            "registered (ADRs 0040, 0023)."
        )


# The post step `has_rho` reports (#502); `has_hm3` reports the Indexed
# Variant Subset `audit_indexed_subsets.DEFAULT_SUBSET_NAME`.
RHO_STEP: str = "rho"

# The post step `has_clumps` reports (#526), and the counts its JSON prints.
CLUMP_STEP: str = "clump"
CLUMP_COUNT_FIELDS: tuple[str, ...] = ("n_loci_5e8", "n_unclumped_5e8")

# The `observed` keys #502 added, which `ogstores.backfill_observed` writes into
# records registered before them.
STORE_FACT_FIELDS: tuple[str, ...] = ("store_bytes", "has_hm3", "has_rho", "n_top_hits")


def _phase_step(
    planned_steps: list[Step], step_records: Mapping[str, Mapping[str, Any]], name: str
) -> tuple[str, Mapping[str, Any] | None] | None:
    """The phase's planned step `name` (or its completion-phase counterpart) and its record.

    None when the phase plans no such step; the record is None when it plans one and has none.
    """
    planned = [step.name for step in planned_steps if step.name in (name, completion_step_name(name))]
    if not planned:
        return None
    return planned[0], step_records.get(planned[0])


def _step_built(
    planned_steps: list[Step],
    step_records: Mapping[str, Mapping[str, Any]],
    name: str,
    *,
    unplanned: bool | None,
) -> bool | None:
    """Whether the phase ran step `name` (or its completion-phase counterpart) and it succeeded.

    `unplanned` when the phase plans no such step; None when it plans one and
    no record says how it ended.
    """
    found = _phase_step(planned_steps, step_records, name)
    if found is None:
        return unplanned
    record = found[1]
    if record is None:
        return None
    return record.get("success") is True and record.get("exit_code") == 0


def store_facts(
    planned_steps: list[Step],
    step_records: Mapping[str, Mapping[str, Any]],
    store_dir: Path | None,
) -> dict[str, Any]:
    """The `STORE_FACT_FIELDS` of the Store a phase published, read without opening it (#502).

    `planned_steps` are the publishing phase's, and `step_records` their
    records. `store_dir` is the published Store, or None when there is none to
    measure.

    A recipe that declares no HM3 subset built none, so `has_hm3` is false. A
    recipe that runs no `rho` step says nothing about a Rho Matrix built by hand
    outside it (OGS-00022's), so `has_rho` is then null, never false.
    """
    return {
        "store_bytes": (
            store_size_on_disk(store_dir) if store_dir is not None and store_dir.is_dir() else None
        ),
        "has_hm3": _step_built(
            planned_steps, step_records, indexed_subset_step_name(DEFAULT_SUBSET_NAME), unplanned=False
        ),
        "has_rho": _step_built(planned_steps, step_records, RHO_STEP, unplanned=None),
        # No step prints a top-hit count, so there is nothing to record until
        # opengwas/opengwasdb#488's `info --json` does; a recipe with
        # `post.top_hits: false` builds no Top-Hit Index, so null there is final.
        "n_top_hits": None,
    }


def clump_facts(
    planned_steps: list[Step],
    step_records: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """`has_clumps`, `n_loci_5e8` and `n_unclumped_5e8` of the phase: whether `clump` ran, and the counts it printed (#526).

    A recipe that plans no `clump` step says nothing about Clumps built by hand, so
    `has_clumps` is then null, never false (as `has_rho`). The counts are the engine's
    own, read from the step's stdout JSON and never computed here: a step that printed
    no such key, or null (it clumped nothing), records null; a present value that is not a non-negative integer is
    refused, since null would read as "reported nothing" (#322).
    """
    built = _step_built(planned_steps, step_records, CLUMP_STEP, unplanned=None)
    facts: dict[str, Any] = {"has_clumps": built, "n_loci_5e8": None, "n_unclumped_5e8": None}
    if built is not True:
        return facts
    step_name, record = _phase_step(planned_steps, step_records, CLUMP_STEP)  # type: ignore[misc]
    where = record.get("record_path") or f"records/{step_name}.json"
    payload = _extract_json_from_text(record.get("stdout", "")) or {}
    for key in CLUMP_COUNT_FIELDS:
        facts[key] = _reported_count(payload, key, step_name, where, nullable=True)
    return facts


def read_format_version(store_dir: Path) -> str:
    """The `format_version` of the Store at `store_dir`, read by `ogstores.store_info.store_info` (#512).

    `opengwasdb info --format json` is the only reader (ADR 0023). Raises
    ValueError, naming why, when the command fails, prints no JSON, or reports
    no format version; the callers decide what a failure means.
    """
    try:
        info = store_info(store_dir)
    except OSError as exc:
        raise ValueError(f"`opengwasdb info` could not run: {exc}") from exc
    version = info.get("format_version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"`opengwasdb info` reported no format_version for {store_dir}")
    return version


def read_completion_state(store_dir: Path) -> str | None:
    """The `completion_state` `opengwasdb info` reports for the Store at `store_dir`, or None when it reports none.

    The one reader is `store_info` (ADR 0023). A Store rewritten to 0.3.0 is
    measured here because a replaced 0.2.x record may predate #307 and carry
    none (#525); an ordinary build reads it from the plan
    (`published_completion_state`). Raises ValueError as `read_format_version`
    does when `info` cannot be read.
    """
    try:
        info = store_info(store_dir)
    except OSError as exc:
        raise ValueError(f"`opengwasdb info` could not run: {exc}") from exc
    state = info.get("completion_state")
    return state if isinstance(state, str) and state else None


def harvest_observed_measurements(
    planned_steps: list[Step],
    step_records: dict[str, dict[str, Any]],
    bundle_obj: Bundle,
    *,
    is_resumed: bool = False,
    manifest_path: Path | None = None,
    earlier_records: Mapping[str, dict[str, Any]] | None = None,
    store_dir: Path | None = None,
    unread: list[str] | None = None,
) -> dict[str, Any]:
    """Harvest observed measurements from step records without opening any Store (ADR 0023).

    `store_dir` is the Store this phase publishes, whose size is a stat of its
    files (`store_facts`, #502). When no step reported `format_version`, it is
    read from that Store with `opengwasdb info --format json` (#512); a failed
    read leaves it `None` and appends the reason to `unread`.

    `earlier_records` are the records of the release's phases before this
    one: a completion phase's build phase (ADR 0037). The elapsed total counts
    them, so `build_elapsed_s` is every step of the release, and a completion
    carries the rsid-conflict counts its build reported, because the builder
    that completes a Store reports none (#225).
    """
    total_elapsed = sum(
        float(rec.get("elapsed_seconds", 0.0))
        for rec in [*(earlier_records or {}).values(), *step_records.values()]
    )

    # The phase this register publishes; a plan with no step of its own phase is
    # refused before it gets here.
    phase = planned_steps[0].phase if planned_steps else BUILD_PHASE

    # Only a step that printed it can report the format version; none is
    # assumed, because 0.1.0 Stores were registered as "1.0" (#135, #195).
    format_version: str | None = None
    n_variants: int | None = None
    n_analyses: int | None = None
    n_associations: int | None = None
    association_coverage: str | None = None
    reference_assembly: str | None = None
    rsid_conflicts: dict[str, Any] | None = None
    validate_status, _, _ = validate_verdict(step_records.get(phase_validate_step(planned_steps)))

    # 1. Harvest from build or complete record
    producing_step = next((s.name for s in planned_steps if s.name in ("build", "complete")), None)
    if producing_step and producing_step in step_records:
        rec = step_records[producing_step]
        where = rec.get("record_path") or f"records/{producing_step}.json"
        stdout_json = _extract_json_from_text(rec.get("stdout", ""))
        if stdout_json:
            if "n_variants" in stdout_json and isinstance(stdout_json["n_variants"], int):
                n_variants = stdout_json["n_variants"]
            if "n_analyses" in stdout_json and isinstance(stdout_json["n_analyses"], int):
                n_analyses = stdout_json["n_analyses"]
            n_associations = _reported_association_count(stdout_json, producing_step, where)
            association_coverage = _reported_observed_text(
                stdout_json, "association_coverage", producing_step, where
            )
            require_declared_association_coverage(
                association_coverage, bundle_obj, producing_step, where
            )
            reference_assembly = _reported_observed_text(
                stdout_json, "reference_assembly", producing_step, where
            )
            if "format_version" in stdout_json and isinstance(stdout_json["format_version"], str):
                format_version = stdout_json["format_version"]
            rsid_conflicts = _reported_rsid_conflicts(rec)
        else:
            stdout_text = rec.get("stdout", "")
            m_var = re.search(r"(\d+)\s+variants", stdout_text)
            if m_var:
                n_variants = int(m_var.group(1))
            m_ana = re.search(r"(\d+)\s+analyses", stdout_text)
            if m_ana:
                n_analyses = int(m_ana.group(1))

    # A step's report wins; otherwise the engine's own `info` names the format
    # (#512). A failure is recorded by the caller, never defaulted.
    if format_version is None:
        try:
            if store_dir is None or not store_dir.is_dir():
                raise ValueError(f"no Store directory to read the format from: {store_dir}")
            format_version = read_format_version(store_dir)
        except ValueError as exc:
            if unread is not None:
                unread.append(str(exc))

    # 2. The validate record carries only its verdict: its JSON has exactly the
    # keys `validate_verdict` accepts, so it reports no measurement (#195).

    # A release that completes its own Store publishes twice under one id, and
    # the completed Store inherits the build's rsid harvest: `complete-hybrid`
    # reports no `rsid_conflicts`, so the phase that publishes the shipped Store
    # carries the counts of the build record it verified, unless its own builder
    # reported them (#225, ADR 0037).
    if rsid_conflicts is None and phase == COMPLETION_PHASE:
        build_record = (earlier_records or {}).get("build")
        if build_record is not None:
            rsid_conflicts = _reported_rsid_conflicts(build_record)

    # Fallback for n_analyses from the derived build manifest, if the builder did
    # not print it. Count the built manifest, never the bundle's audit table:
    # the bundle retains `exclude_from_build` rows that the build skipped, so
    # counting it would over-count by exactly those rows (ADR 0025).
    if n_analyses is None and manifest_path is not None and manifest_path.is_file():
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                lines = [l for l in f if l.strip()]
                n_analyses = max(0, len(lines) - 1)
        except Exception:
            pass

    # No fallback for n_associations: `n_variants * n_analyses` counts a Dense
    # Store's matrix cells, and an Observed-Only Store has many empty cells, so
    # the product looks right and is wrong (#322). Only a step that reported the
    # count can fill it, or the record says null.

    observed: dict[str, Any] = {
        "format_version": format_version,
        "n_analyses": n_analyses,
        "n_variants": n_variants,
        "n_associations": n_associations,
        "association_coverage": association_coverage,
        "reference_assembly": reference_assembly,
        **store_facts(planned_steps, step_records, store_dir),
        **clump_facts(planned_steps, step_records),
        "build_elapsed_s": round(total_elapsed, 3),
        "validate_status": validate_status,
        "completion_state": published_completion_state(bundle_obj, phase),
        # The id `opengwasdb info` reports for the Store, set by `register_release`
        # once it has verified it against the plan (#627).
        "release_id": None,
    }

    # Variant-reference provenance (issue #148). A declared pre-stage records
    # whether this run extracted the artifact or found it already provided; a
    # build option naming an artifact with no declared pre-stage (OGS-00004/5)
    # records it as provided. A release that uses no variant reference carries
    # no key at all, matching the existing conditional `resumed` note.
    variant_reference_record = step_records.get("variant-reference")
    if variant_reference_record is not None:
        observed["variant_reference"] = (
            "provided" if variant_reference_record.get("skipped") is True else "extracted"
        )
    elif producing_step is not None:
        # The block that produced this Store: `build` or `complete`, which for a
        # release completing its own Store depends on the phase (ADR 0037).
        phase_options = (bundle_obj.build.get(producing_step) or {}).get("options") or {}
        if "variant-reference" in phase_options:
            observed["variant_reference"] = "provided"

    if is_resumed:
        observed["resumed"] = True

    # Absent only when no record reported the block, as a builder older than the
    # option or a non-Hybrid one does; a Hybrid build that compared no names
    # reports null counts, which are written as reported (#225).
    if rsid_conflicts is not None:
        observed["rsid_conflicts"] = rsid_conflicts

    return observed


def _write_yaml_atomically(data: dict[str, Any], dest_path: Path) -> None:
    """Atomically write data to dest_path using a temporary file and os.replace."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest_path.with_name(f".{dest_path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    payload = _dump_yaml(data)
    with open(temp_path, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp_path, dest_path)
    run.fsync_dir(dest_path.parent)


# The durable steps of a publication, in order: a crash between any two leaves
# a state `complete_publication` recognises and finishes (#195). Tests inject a
# crash at each through `run.fault_boundary`. A replaced Store is either
# archived (`old-store-archived`) or, by a completion phase, deleted: part-way
# through (`old-store-deleting`), then wholly (`old-store-deleted`) (#309).
PUBLICATION_BOUNDARIES: tuple[str, ...] = (
    "publication-started",
    "marker-written",
    "store-set-aside",
    "store-published",
    "old-store-archived",
    "old-store-deleting",
    "old-store-deleted",
    "old-records-archived",
    "old-record-archived",
    "record-written",
    "register-record-written",
    "marker-removed",
)
_MARKER_KEYS: frozenset[str] = frozenset({
    "store_id",
    "archive",
    "snapshot",
    "replaced_store",
    "bundle_validation",
    "previous_validation",
    "validation_yaml",
    "register_record",
    "written_at",
})
# What becomes of the Store a publication replaces (`replaced_store`): a
# forced run archives it, and a completion phase deletes it (ADR 0037, #309).
ARCHIVE_REPLACED_STORE = "archive"
DELETE_REPLACED_STORE = "delete"

# Who finishes a pending publication: `complete_publication`'s `by` (#627). A
# corrected rebuild's interrupted publication waits for its operator (ADR 0045,
# amendment of 17 Dec 2026), so this is the one admission every caller passes.
#: A run or command that meets a marker on its way: it finishes an ordinary one, never a correction's.
BY_ROUTE = "route"
#: `release <ID> --recover-publication`: that Store's operator, explicitly, for that Store only.
BY_OPERATOR = "operator"
#: The publication's own commit, by the call or entry-point run that wrote the marker.
BY_OWN_RUN = "own-run"
_ADMISSIONS: frozenset[str] = frozenset({BY_ROUTE, BY_OPERATOR, BY_OWN_RUN})


def awaiting_operator(store_id: str) -> str:
    """Why a corrected rebuild's interrupted publication is left, and the one command that finishes it."""
    return (
        f"the interrupted publication of {store_id} is a corrected rebuild's; it is left as it is "
        f"for its operator (ADR 0045, amendment of 17 Dec 2026). Check the staged Store, then run "
        f"`pixi run release {store_id} --recover-publication` to finish it"
    )


def written_by_run(marker: Mapping[str, Any], release_run: str | None) -> bool:
    """Whether the entry-point run stamped `release_run` wrote `marker`: one written before it started did not.

    The entry point recovers or refuses every marker it finds before its jobs
    run, so under it a marker no older than the run is the run's own.
    """
    if not release_run or not run._STAMP_PATTERN.match(str(release_run)):
        return False
    started = datetime.datetime.strptime(release_run, "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)
    try:
        written = datetime.datetime.fromisoformat(str(marker.get("written_at")).replace("Z", "+00:00"))
    except ValueError:
        return False
    return written.tzinfo is not None and written >= started


def _marker_record(marker: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    try:
        record = yaml.safe_load(marker.get(key) or "")
    except yaml.YAMLError:
        return {}
    return record if isinstance(record, Mapping) else {}


def published_release_id(marker: Mapping[str, Any]) -> str:
    """The `release_id` a marker's Validation Record publishes, or a refusal: no id, no publication."""
    observed = _marker_record(marker, "validation_yaml").get("observed")
    rid = observed.get("release_id") if isinstance(observed, Mapping) else None
    if not isinstance(rid, str) or not rid:
        raise release_identity.ReleaseIdentityError(
            "the pending publication's Validation Record names no release_id, so whether the Store served it "
            "is unknown"
        )
    return rid


def same_id_addition(marker: Mapping[str, Any], b: bundle.Bundle) -> bool:
    """Whether a marker publishes an in-place addition under the id of the release it adds to (ADR 0044, #627).

    An addition keeps its release's `release_id`, so a staged copy of a
    serving Store that gains a Rho Matrix publishes an id serving has served:
    that is the release, not a collision. It is one only when the marker
    says so throughout: its Validation Record's last `post_additions` entry,
    written with the marker, names the id; the record it replaces published
    that id (`bundle.record_release_ids`, read as `b`'s); the marker's verified identity is that id; and it is no
    corrected rebuild. `verify_staged` has already held the staged Store to
    that identity. Any other marker meets the collision check.
    """
    identity = marker.get("identity")
    if not isinstance(identity, Mapping) or identity.get(release_identity.CORRECTION) or "increment" in marker:
        return False
    candidate = identity.get("release_id")
    additions = _marker_record(marker, "validation_yaml").get("post_additions")
    last = additions[-1] if isinstance(additions, list) and additions else None
    previous = _marker_record(marker, "previous_validation")
    if not (isinstance(candidate, str) and candidate and isinstance(last, Mapping)
            and last.get("release_id") == candidate and last.get("added_at") == marker.get("written_at")
            and previous.get("status") in bundle.VALIDATED_RECORD_STATUSES):
        return False
    return b.store_id == marker.get("store_id") and bundle.record_release_ids(b, previous)[0] == candidate


def _dump_yaml(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False)


def write_text_atomically(text: str, dest_path: Path) -> None:
    """Atomically write text to dest_path using a temporary file and os.replace.

    A file that already holds exactly `text` is left alone. Its mtime is
    evidence: a record rewritten with identical bytes looks newer than the job
    that consumed it, and Snakemake then reschedules that job (#303). Atomic
    writes mean an existing file holds either the previous content or the new
    one, never a half-written mix, so this comparison never sees a torn file.
    """
    write_bytes_atomically(text.encode("utf-8"), dest_path)


def write_bytes_atomically(data: bytes, dest_path: Path) -> None:
    """`write_text_atomically` for bytes, written exactly as given: no newline is translated."""
    try:
        if dest_path.read_bytes() == data:
            return
    except OSError:
        pass
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest_path.with_name(f".{dest_path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    with open(temp_path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp_path, dest_path)
    run.fsync_dir(dest_path.parent)


def _record_already_written(record_p: Path, record_data: dict[str, Any]) -> bool:
    """Whether `record_p` already holds exactly `record_data`.

    The same argument as `write_text_atomically`: an identical rewrite would
    only bump the record's mtime, and a step record's mtime is what tells
    Snakemake whether the job that consumed it is still up to date (#303).
    """
    try:
        return json.loads(record_p.read_text(encoding="utf-8")) == record_data
    except (OSError, ValueError):
        return False


def _exists(path: Path) -> bool:
    return os.path.lexists(path)


def _delete_tree(path: Path) -> None:
    """Remove a replaced Store from its deletion name, from wherever a crash stopped it (#309)."""
    for n, entry in enumerate(sorted(path.iterdir())):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
        if n == 0:
            run.fault_boundary("old-store-deleting")
    path.rmdir()


def _correction_marker(marker: dict[str, Any], store_id: str, root: Path) -> bool:
    """Whether a marker's correction keys are a same-ID correction's (#619).

    It is marked a correction, archives the Store it replaces, and stages its
    `work/` files in the Store's own `work/`.
    """
    identity, work = marker.get("identity"), marker.get(CORRECTION_WORK)
    if not (isinstance(identity, dict) and identity.get(release_identity.CORRECTION) is True):
        return False
    # A correction replaces a published Store, which it archives with its `work/` files.
    if not isinstance(marker.get("archive"), str):
        return False
    sealed = marker.get(release_identity.SEALED)
    if not (sealed is False or release_identity.is_marker_spec(sealed)) or not isinstance(work, dict):
        return False
    staged, files = work.get("staged"), work.get("files")
    if not isinstance(staged, str) or Path(staged).parent.resolve() != paths.work_dir(store_id, root=Path(root)).resolve():
        return False
    if set(work) - {"staged", "files", CORRECTION_BUNDLE}:
        return False
    rows = work.get(CORRECTION_BUNDLE, {"before": "", "after": ""})
    if not (isinstance(rows, dict) and set(rows) == {"before", "after"}):
        return False
    return isinstance(files, dict) and bool(files) and all(
        name in CORRECTION_WORK_FILES and isinstance(f, dict) and set(f) == {"before", "after"}
        for name, f in files.items())


def load_publication_marker(store_id: str, root: Path) -> dict[str, Any] | None:
    marker_p = paths.publication_marker(store_id, root=root)
    if not _exists(marker_p):
        return None
    try:
        marker = json.loads(marker_p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PublicationError(f"Cannot read the pending publication {marker_p}: {exc}") from exc
    # Recognise the current marker, the Increment extension, and the marker before #309, which
    # has no `replaced_store`. A crash may have left the older one, and it
    # meant what it still means: a replaced Store is archived. `identity` is
    # #627's; a marker without it publishes no staged Store (`complete_publication`).
    # A same-ID correction's adds its seal and the `work/` files it refreshes (#619).
    if (
        not isinstance(marker, dict)
        or set(marker) - {"identity"} not in (
            _MARKER_KEYS, _MARKER_KEYS | {"increment"}, _MARKER_KEYS - {"replaced_store"},
            _MARKER_KEYS | _CORRECTION_MARKER_KEYS,
        )
        or marker.get("store_id") != store_id
        or (CORRECTION_WORK in marker and not _correction_marker(marker, store_id, root))
    ):
        raise PublicationError(f"{marker_p} is not a publication marker for {store_id}")
    if "replaced_store" not in marker:
        marker["replaced_store"] = None if marker["archive"] is None else ARCHIVE_REPLACED_STORE
    store_dir_p = paths.store_dir(store_id, root=root)
    archive, snapshot = marker["archive"], marker["snapshot"]
    if archive is not None and Path(archive).parent != store_dir_p / paths.REPLACED_DIRNAME:
        raise PublicationError(f"{marker_p} names an archive outside {store_dir_p}: {archive}")
    if snapshot is not None and (
        Path(snapshot).parent != store_dir_p
        or not Path(snapshot).name.startswith(paths.FORCE_SNAPSHOT_PREFIX)
    ):
        raise PublicationError(f"{marker_p} names a snapshot outside {store_dir_p}: {snapshot}")
    return marker


def publication_register_step(marker: Mapping[str, Any]) -> str:
    """The register record a publication writes: `register`, or a completion phase's (ADR 0037)."""
    record = marker.get("register_record")
    step = record.get("step") if isinstance(record, Mapping) else None
    if step not in REGISTER_STEPS.values():
        raise PublicationError(
            f"The publication of {marker.get('store_id')} writes no register record of a phase: {step!r}"
        )
    return str(step)


def finish_build_phase_publication(
    store_id: str, root: Path | str, *, staged_registry: Path | None = None, release_run: str | None = None,
) -> bool:
    """Finish the build phase's deferred publication before the completion phase stages (ADR 0037).

    Under the entry point a register job leaves `publication.json` for the
    entry point to remove once Snakemake has recorded that job complete
    (#195). A release that completes its own Store builds, publishes and
    completes it in one run, so its first completion-phase step starts while
    the build phase's marker still stands. It must not stage the completed
    Store beside it: a staged Store beside a pending first publication is a
    state `complete_publication` refuses, after a crash as much as now.

    The step that calls this runs only once Snakemake has recorded the build
    phase's register job complete: it consumes `records/register.json`, and
    Snakemake runs no job over an output it still marks incomplete. So
    finishing the publication here, marker last, is what the entry point's
    settlement would do. A pending publication of any other phase is not this
    function's to finish and is refused. A corrected rebuild's is finished
    only when the entry-point run `release_run` wrote it (`written_by_run`);
    one left by an earlier run waits for its operator. Returns whether one
    was finished.
    """
    resolved_root = Path(root)
    marker = load_publication_marker(store_id, resolved_root)
    if marker is None:
        return False
    if publication_register_step(marker) != REGISTER_STEPS[BUILD_PHASE]:
        raise run.PublicationPendingError(
            f"Cannot complete {store_id}: the publication "
            f"{paths.publication_marker(store_id, root=resolved_root)} has not finished; "
            "`pixi run release` completes it first"
        )
    by = BY_OWN_RUN if written_by_run(marker, release_run) else BY_ROUTE
    complete_publication(store_id, resolved_root, staged_registry=staged_registry, by=by)
    return True


def forced_completion(release_run: str | None, store_id: str, root: Path | str) -> bool:
    """Whether the entry-point run `release_run` forced the release whose completion phase registers (#309).

    A forced run's completion phase archives the Store it replaces, as every
    forced replacement does, where an unforced one deletes it. The entry point
    forces a release through its records snapshot (`run.forced_by_transaction`),
    but the build phase's publication has moved that snapshot into its archive,
    `replaced/<release_run>/`, by then. So it is the build phase's register
    record, which names that archive, that says the run was forced. A null
    `replaced_archive`, or another run's archive, means it was not.

    So does a record with no `replaced_archive` at all. The field arrived with
    #195, and `register` has written it ever since, so such a record was
    written by a run before #195; and a forced run reruns the build phase and
    rewrites `register.json`, so this run did not force it. Every Store
    published before #195 has such a record, and completing one under its own
    id (#305) meets it. A record that exists but is not a readable JSON object,
    or whose `replaced_archive` is neither text nor null, is refused rather
    than read as unforced, which would delete what a forced run archives.
    `run.load_record` reads an unreadable record as a missing one, so the
    record is read here.
    """
    if not release_run:
        return False
    record_p = paths.record_path(store_id, REGISTER_STEPS[BUILD_PHASE], root=root)
    if not _exists(record_p):
        # Nothing published to replace: `register_release` refuses that itself.
        return False
    try:
        record = json.loads(record_p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RegisterError(
            f"Cannot tell whether the run {release_run} forced {store_id}: the build phase's register "
            f"record {record_p} cannot be read: {exc}. Nothing was changed."
        ) from exc
    if not isinstance(record, dict):
        raise RegisterError(
            f"Cannot tell whether the run {release_run} forced {store_id}: the build phase's register "
            f"record {record_p} is not a JSON object. Nothing was changed."
        )
    replaced_archive = record.get("replaced_archive")
    if not isinstance(replaced_archive, (str, type(None))):
        raise RegisterError(
            f"Cannot tell whether the run {release_run} forced {store_id}: the build phase's register "
            f"record {record_p} has `replaced_archive` {replaced_archive!r}, not an archive path or null. "
            "Nothing was changed."
        )
    return replaced_archive == str(paths.replaced_dir(store_id, release_run, root=root))


def remove_publication_marker(store_id: str, root: Path | str) -> None:
    """Remove a finished publication's marker: always the transaction's last step (#195)."""
    marker_p = paths.publication_marker(store_id, root=root)
    marker_p.unlink()
    run.fsync_dir(marker_p.parent)
    run.fault_boundary("marker-removed")


def complete_publication(
    store_id: str, root: Path | str, *, finalize: bool = True, staged_registry: Path | None = None,
    by: str = BY_ROUTE, sealed: release_identity.Seal | None = None,
) -> dict[str, Any] | None:
    """Finish a pending publication from wherever it stopped (#195).

    `register_release` writes `publication.json` once it has verified every
    record and assembled the Validation Record, and then calls this function.
    The entry point calls it again for any marker a crash left behind. Each
    step checks what is already done, so the function is idempotent, and the
    marker is removed last, only when everything below agrees. Before any
    step, the staged Store, or the live one when a crash left it renamed into
    place, must be the one the marker verified (#627):

    1. The staged Store is published. For a replacement, the old Store is first
       set aside as `.backup`. After the swap a forced run renames it into the
       archive. A completion phase deletes it (ADR 0037, #309): it renames it
       into the archive under a deletion name, then removes that tree. The
       marker's `replaced_store` says which, and a marker written before #309,
       which lacks it, archives.
    2. For a replacement, the run's records snapshot moves into the archive as
       `records/`, and the replaced Validation Record is written there. A
       completion phase takes no snapshot (ADR 0037): the release it replaces
       is its own build phase's, whose records stay in `records/`, and a copy
       of that release's `records/register.json` joins the archive instead.
       When it deleted the Store, so does a copy of the passing
       `records/completion-observed-view-check.json` that let it.
    3. The new `validation.yaml` and the phase's register record
       (`records/register.json`, or `records/completion-register.json`) are
       written from the marker.
    4. With `finalize`, the marker is removed. The entry point passes False and
       removes it itself, after Snakemake has finished the register job and
       any mark that a killed job left `register.json` incomplete is cleared.
       So a crash before then always leaves a marker for the next run.

    A state that fits no step, such as neither a Store nor a staged Store, is
    raised as `PublicationError` and the marker is kept. Returns the marker, or
    None when nothing was pending.

    `by` is the one admission (#627; ADR 0045, amendment of 17 Dec 2026): a
    corrected rebuild's marker is finished only `BY_OPERATOR` or `BY_OWN_RUN`,
    and any route that meets one on its way (`BY_ROUTE`) is refused with
    `CorrectionPendingError` before anything changes. A staged recovery
    (`staged_registry`, not `BY_OWN_RUN`) also reads the serving deployment's
    history again before it renames or records anything, and refuses an id
    serving has claimed meanwhile; its own Store, renamed into place in the
    staged root, is no claim.

    `sealed` is a route's own seal of the staged Store it has just digested
    under its run lock (`release_identity.Seal`, #619 review). Only its own run
    (`BY_OWN_RUN`) passes one: the engine's identity is read again and the seal
    checked in place of a second content digest. Every other admission reads
    the digest again. A marker that names a sealed Store (`SEALED`) has its
    files' owner write bit given back once it is published. A correction's
    marker that names refreshed `work/` files (`CORRECTION_WORK`) has them put
    in place before the records are written (`_apply_correction_work`).
    """
    if by not in _ADMISSIONS:
        raise ValueError(f"unknown admission {by!r}; expected one of {sorted(_ADMISSIONS)}")
    resolved_root = Path(root)
    if staged_registry is not None:
        marker_path = paths.publication_marker(store_id, root=resolved_root)
        paths.require_unlinked_stage_path(marker_path, resolved_root)
        paths.require_stage_write_path(marker_path, resolved_root)
    marker = load_publication_marker(store_id, resolved_root)
    if marker is None:
        return None
    if release_identity.interrupted_correction(marker) and by == BY_ROUTE:
        raise CorrectionPendingError(
            f"Cannot complete the publication of {store_id} ({paths.publication_marker(store_id, root=resolved_root)}) "
            f"on the way: {awaiting_operator(store_id)}. Nothing was changed."
        )
    if staged_registry is not None:
        # A shared file can appear after register checked the tree and wrote the marker.
        paths.require_stage_release_writes(store_id, resolved_root, staged_registry)
        validation = staged_registry / store_id / "validation.yaml"
        paths.require_no_serving_aliases((paths.store_dir(store_id, root=resolved_root), validation.parent, validation))
        if marker["bundle_validation"] != str(validation.resolve()):
            raise paths.StageIsolationError(
                f"pending publication names {marker['bundle_validation']!r}; expected {validation}"
            )
    increment_exchange_pending = False
    if "increment" in marker:
        from ogstores import increment_recovery

        if staged_registry is None:
            raise PublicationError("Increment recovery requires explicit isolated staging roots")
        resolved_root, staged_registry = paths.staged_roots(resolved_root, staged_registry)
        increment_exchange_pending = increment_recovery.verify_recovery(
            marker, store_id, resolved_root, staged_registry,
        )
    register_step = publication_register_step(marker)
    marker_p = paths.publication_marker(store_id, root=resolved_root)
    store_p = paths.store_path(store_id, root=resolved_root)
    partial_p = paths.partial_store_path(store_id, root=resolved_root)
    backup_p = paths.backup_store_path(store_id, root=resolved_root)
    store_dir_p = store_p.parent

    def stuck(state: str) -> PublicationError:
        return PublicationError(
            f"Cannot complete the publication of {store_id} ({marker_p}): {state}. "
            "Nothing was changed; the marker is kept for an operator."
        )

    # A staged Store is published only while it is the one the marker verified
    # (#627); once a crash has left it renamed into place, the live Store is
    # verified in its stead, before anything is moved or recorded. An old Store
    # still in place with nothing staged fits no step and is refused either way.
    # An Increment's recovery verifies its own (`increment_recovery`).
    verified = partial_p if _exists(partial_p) else store_p if _exists(store_p) else None
    if verified is not None and "increment" not in marker:
        try:
            if sealed is not None and by == BY_OWN_RUN:
                release_identity.verify_sealed(marker.get("identity"), verified, sealed)
            else:
                release_identity.verify_staged(marker.get("identity"), verified)
            staged_bundle = None if staged_registry is None else bundle.load(store_id, registry_root=staged_registry)
            if staged_bundle is not None and by != BY_OWN_RUN and not same_id_addition(marker, staged_bundle):
                # Serving may have published the id since the marker was written.
                release_identity.require_unclaimed(
                    staged_bundle, resolved_root, marker["identity"]["release_id"], serving_only=True,
                )
        except release_identity.ReleaseIdentityError as exc:
            raise stuck(str(exc)) from exc
    if CORRECTION_WORK in marker:
        # Both `work/` files, and the bundle's rows, must be replayable before either Store moves (#619 review 2).
        _require_correction_work_replayable(marker[CORRECTION_WORK], store_id, resolved_root, stuck,
                                            Path(marker["bundle_validation"]).with_name("analyses.tsv"))
    if "increment" in marker and by != BY_OWN_RUN:
        # An Increment's replay too, with the id its verified record publishes
        # (`increment_recovery.verify_recovery` bound it), before anything moves.
        try:
            release_identity.require_unclaimed(
                bundle.load(store_id, registry_root=staged_registry), resolved_root,
                published_release_id(marker), serving_only=True,
            )
        except release_identity.ReleaseIdentityError as exc:
            raise stuck(str(exc)) from exc

    if marker["archive"] is None:
        # A first publication: no Store is replaced.
        if not _exists(store_p):
            if not _exists(partial_p):
                raise stuck("neither the Store nor the staged Store exists")
            partial_p.rename(store_p)
            run.fsync_dir(store_dir_p)
            run.fault_boundary("store-published")
        elif _exists(partial_p):
            raise stuck("a Store and a staged Store both exist, but nothing is being replaced")
    else:
        archive = Path(marker["archive"])
        deleting = marker["replaced_store"] == DELETE_REPLACED_STORE
        # A Store to delete moves into the archive under a deletion name, in
        # one rename, as a Store to archive moves in under its own. Removing
        # the tree is not atomic, so the name marks one half-deleted. The
        # archive exists from that rename on, so an archive with neither the
        # tree nor a `.backup` means the deletion is done.
        archived_store = archive / (f"{store_p.name}.deleting" if deleting else store_p.name)
        deleted = deleting and _exists(archive) and not _exists(archived_store) and not _exists(backup_p)
        if _exists(archived_store) or deleted:
            if _exists(backup_p):
                raise stuck(f"both {archived_store} and {backup_p} exist")
            if not _exists(store_p):
                raise stuck(f"the old Store is archived but no Store is published at {store_p}")
        else:
            if not _exists(backup_p):
                if not (_exists(store_p) and _exists(partial_p)):
                    raise stuck("the Store to replace or its replacement is missing")
                store_p.rename(backup_p)
                run.fsync_dir(store_dir_p)
                run.fault_boundary("store-set-aside")
            if not _exists(store_p):
                if not _exists(partial_p):
                    raise stuck(f"the old Store is at {backup_p} but the staged Store is missing")
                partial_p.rename(store_p)
                run.fsync_dir(store_dir_p)
                run.fault_boundary("store-published")
            archive.mkdir(parents=True, exist_ok=True)
            if "increment" in marker:
                # Persist the archive's path before the previous Store enters it.
                run.fsync_dir(archive.parent)
                run.fsync_dir(store_dir_p)
            backup_p.rename(archived_store)
            run.fsync_dir(archive)
            run.fsync_dir(store_dir_p)
            if not deleting:
                run.fault_boundary("old-store-archived")
        if deleting and _exists(archived_store):
            _delete_tree(archived_store)
            run.fsync_dir(archive)
            run.fault_boundary("old-store-deleted")

        snapshot = Path(marker["snapshot"]) if marker["snapshot"] else None
        if snapshot is not None and _exists(snapshot):
            run.archive_force_snapshot(snapshot, archive)
            run.fault_boundary("old-records-archived")
        if register_step != REGISTER_STEPS[BUILD_PHASE]:
            # The replaced release's register record, and for a deleted Store
            # the passing verdict that let it go.
            kept = [(REGISTER_STEPS[BUILD_PHASE], "the register record of the release being replaced")]
            if deleting:
                kept.append((OBSERVED_VIEW_CHECK_STEP, "the Observed-View Check record that let it be deleted"))
            for step, what in kept:
                record_p = paths.record_path(store_id, step, root=resolved_root)
                archived_record = archive / "records" / record_p.name
                if not _exists(archived_record):
                    if not _exists(record_p):
                        raise stuck(f"{what}, {record_p}, is missing")
                    write_text_atomically(record_p.read_text(encoding="utf-8"), archived_record)
                    run.fault_boundary("old-records-archived")
        if marker["previous_validation"] is not None and not _exists(archive / "validation.yaml"):
            write_text_atomically(marker["previous_validation"], archive / "validation.yaml")
            run.fault_boundary("old-record-archived")

    seal_spec = marker.get(release_identity.SEALED)
    if seal_spec and _exists(store_p):
        release_identity.unseal(store_p, sealed if sealed is not None and by == BY_OWN_RUN else seal_spec)
    if CORRECTION_WORK in marker:
        _apply_correction_work(marker[CORRECTION_WORK], store_id, resolved_root, Path(marker["archive"]), stuck,
                               Path(marker["bundle_validation"]).with_name("analyses.tsv"))
    if "increment" in marker:
        increment_recovery.apply_bundle_and_work(
            marker, store_id, resolved_root, staged_registry, exchange_pending=increment_exchange_pending,
        )
    else:
        write_text_atomically(marker["validation_yaml"], Path(marker["bundle_validation"]))
    run.fault_boundary("record-written")
    register_record_p = paths.record_path(store_id, register_step, root=resolved_root)
    if not _record_already_written(register_record_p, marker["register_record"]):
        run.write_record_atomically(marker["register_record"], register_record_p)
    run.fault_boundary("register-record-written")
    if finalize:
        remove_publication_marker(store_id, resolved_root)
    return marker


#: The marker key of a correction's refreshed `work/` files (#619 review): where the new files wait,
#: and each file's sha256 before and after.
CORRECTION_WORK: str = "correction_work"
# The derived `work/` files a correction refreshes: the build manifest and its exclusion audit.
CORRECTION_WORK_FILES: frozenset[str] = frozenset({"analyses.tsv", "analyses.exclusions.json"})
#: The `CORRECTION_WORK` key of the bundle's own `analyses.tsv`, which an effect-scale correction changes
#: (ADR 0046 §10): its sha256 before and after. The new rows wait in the staged directory as
#: `CORRECTION_BUNDLE_ROWS` and are written after the Store is swapped, so the bundle never describes
#: a release that does not serve.
CORRECTION_BUNDLE: str = "bundle_analyses"
CORRECTION_BUNDLE_ROWS: str = "bundle-analyses.tsv"
_CORRECTION_MARKER_KEYS: frozenset[str] = frozenset({release_identity.SEALED, CORRECTION_WORK})


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _correction_files(work: Mapping[str, Any], store_id: str, root: Path,
                      bundle_rows: Path | None) -> list[tuple[Path, Path, Mapping[str, Any], str]]:
    """Each file a correction's marker refreshes: the live path, its staged replacement, its hashes, and its
    name in the archive."""
    staged = Path(str(work.get("staged")))
    files = work.get("files")
    work_dir = paths.work_dir(store_id, root=root)
    found = [(work_dir / str(name), staged / str(name), hashes, f"work/{name}")
             for name, hashes in (files.items() if isinstance(files, Mapping) else [])]
    if isinstance(work.get(CORRECTION_BUNDLE), Mapping):
        if bundle_rows is None:
            raise PublicationError(f"the marker's {CORRECTION_WORK} names the bundle's rows but not where they live")
        found.append((bundle_rows, staged / CORRECTION_BUNDLE_ROWS, work[CORRECTION_BUNDLE], "bundle/analyses.tsv"))
    return found


def _require_correction_work_replayable(work: Mapping[str, Any], store_id: str, root: Path,
                                        stuck: Callable[[str], PublicationError],
                                        bundle_rows: Path | None = None) -> None:
    """Refuse, before anything moves, a correction whose `work/` files a replay could not finish.

    Each live file must be the one the correction replaces, with its staged
    replacement present and intact, or the replacement itself (done). Any
    other state, such as a live file that is neither or a staging directory a
    crash lost, is refused with both Stores where they are.
    """
    files = work.get("files")
    if not isinstance(files, Mapping) or not files:
        raise stuck(f"the marker's {CORRECTION_WORK} names no work files")
    for live, new, hashes, _ in _correction_files(work, store_id, root, bundle_rows):
        current = _sha256(live) if live.is_file() else None
        if current == hashes.get("after"):
            continue
        if current != hashes.get("before"):
            raise stuck(f"{live} is neither the file the correction replaces nor its replacement (sha256 {current})")
        if not new.is_file() or _sha256(new) != hashes.get("after"):
            raise stuck(f"the staged replacement {new} is missing or not the file the marker recorded")


def _apply_correction_work(work: Mapping[str, Any], store_id: str, root: Path, archive: Path,
                           stuck: Callable[[str], PublicationError], bundle_rows: Path | None = None) -> None:
    """Put a correction's refreshed derived manifest and exclusion audit in place, from wherever a crash stopped.

    And, for an effect-scale correction, the bundle's own `analyses.tsv` (`bundle_rows`, `CORRECTION_BUNDLE`),
    which is written only here, after the Store was swapped. Each live file is the one before (it is
    copied into the archive, under `work/` or `bundle/`, then replaced from the staged new file), the
    one after (done), or neither, which fits no step and is refused. The staged files are removed once
    every live file is the new one.
    """
    staged = Path(str(work.get("staged")))
    files = work.get("files")
    if not isinstance(files, Mapping) or not files:
        raise stuck(f"the marker's {CORRECTION_WORK} names no work files")
    for live, new, hashes, kept_as in _correction_files(work, store_id, root, bundle_rows):
        current = _sha256(live) if live.is_file() else None
        if current == hashes.get("after"):
            continue
        if current != hashes.get("before"):
            raise stuck(f"{live} is neither the file the correction replaces nor its replacement (sha256 {current})")
        # Bytes, not text: the hashes are of the bytes, and a CRLF file read as text would come back LF.
        kept = archive / kept_as
        if not _exists(kept):
            write_bytes_atomically(live.read_bytes(), kept)
        if not new.is_file() or _sha256(new) != hashes.get("after"):
            raise stuck(f"the staged replacement {new} is missing or not the file the marker recorded")
        write_bytes_atomically(new.read_bytes(), live)
        run.fault_boundary("correction-work-written")
    if _exists(staged):
        shutil.rmtree(staged)


def unused_archive_stamp(store_id: str, root: Path) -> str:
    """This second's UTC stamp, or it suffixed `-2`, `-3`, ... when that archive exists.

    A forced run of a release that completes its own Store replaces it twice,
    in its build phase and then in its completion phase, and both may fall in
    one second (#304).
    """
    stamp = run.utc_stamp()
    candidate, n = stamp, 1
    while _exists(paths.replaced_dir(store_id, candidate, root=root)):
        n += 1
        candidate = f"{stamp}-{n}"
    return candidate


def recorded_engine(record: Mapping[str, Any]) -> engine.EngineIdentity:
    """The engine one step record names, `unavailable` for whatever it does not (#253)."""
    return engine.EngineIdentity(
        executable=str(record.get("opengwasdb_executable") or engine.UNAVAILABLE),
        commit=str(record.get("opengwasdb_rev") or engine.UNAVAILABLE),
        version=str(record.get("opengwasdb_version") or engine.UNAVAILABLE),
    )


def phase_engine(planned_steps: list[Step], step_records: Mapping[str, Mapping[str, Any]]) -> engine.EngineIdentity:
    """The engine that wrote a phase's Store, read from its step records (#253).

    The Store-producing step's record names it: commit, version and executable
    all come from the executable that ran, never from whichever `opengwasdb` is
    on PATH when register runs. Without a provable one there, the first record,
    by step name, that names a provable commit. A phase may use more than one
    engine (#410); `phase_engines` lists them all, and this one is what the
    single `build_environment` fields keep naming.
    """
    producing = [s.name for s in planned_steps if run.is_store_producing_step(s)]
    for name in producing + sorted(step_records):
        rec = step_records.get(name)
        if rec is not None and engine.is_exact_commit_hash(rec.get("opengwasdb_rev")):
            return recorded_engine(rec)
    return engine.EngineIdentity(engine.UNAVAILABLE, engine.UNAVAILABLE, engine.UNAVAILABLE)


def phase_engines(
    planned_steps: list[Step], step_records: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Every engine a phase's steps ran, each with the steps it ran, in plan order (#410).

    A phase may run under more than one engine of the same format: `validate`
    re-run, or an Indexed Variant Subset added, after the engine moved. Each
    distinct commit and version a step record names is one entry, so a record
    that names no engine is listed as `unavailable` rather than left out.
    """
    return engines_of(
        (step.name, step_records[step.name]) for step in planned_steps if step.name in step_records
    )


def engines_of(named_records: Iterable[tuple[str, Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """`build_environment.engines`: each distinct engine the records name, with its steps, in order (#410).

    A record that names no engine is listed as `unavailable` rather than left
    out. `phase_engines` gives a phase's records in plan order; a rewrite's
    publication gives its two (#533).
    """
    engines: dict[tuple[str, str], list[str]] = {}
    for name, rec in named_records:
        ran = recorded_engine(rec)
        engines.setdefault((ran.commit, ran.version), []).append(name)
    return [
        {"opengwasdb_commit": commit, "opengwasdb_version": version, "steps": steps}
        for (commit, version), steps in engines.items()
    ]


def validator_version(ran: engine.EngineIdentity) -> str:
    """`opengwasdb@<commit>`, or `opengwasdb v<version>` when no commit is provable."""
    return f"opengwasdb@{ran.commit}" if ran.commit != run.UNAVAILABLE else f"opengwasdb v{ran.version}"


def build_validation_record(
    *,
    status: str,
    checks_store: str,
    validated_at: str,
    validator: engine.EngineIdentity,
    wrote_store: engine.EngineIdentity,
    engines: list[dict[str, Any]],
    observed: dict[str, Any],
    warnings: list[str],
    errors: list[str],
    acceptance: Mapping[str, Any] | None = None,
    replaced: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A Validation Record in the shape `register` writes (`docs/release-metadata-schema.md`).

    `validator` ran `validate` (#410) and `wrote_store` wrote the Store (#253).
    Shared by `register_release` and `ogstores.publish_rewrite` (#533), which add
    their own blocks after these.
    """
    record: dict[str, Any] = {
        "status": status,
        "validated_at": validated_at,
        "validator": {"name": VALIDATOR_NAME, "version": validator_version(validator)},
        "build_environment": {
            "opengwasdb_version": wrote_store.version,
            "opengwasdb_commit": wrote_store.commit,
            "python_version": sys.version.split()[0],
            "platform": platform.platform(),
            "engines": engines,
        },
        "observed": observed,
        "checks": {"store": checks_store},
        "warnings": warnings,
        "errors": errors,
    }
    if acceptance is not None:
        record["acceptance"] = dict(acceptance)
    if replaced is not None:
        record["replaced"] = dict(replaced)
    return record


def build_register_record(
    *,
    step: str,
    store_id: str,
    at: str,
    inputs: list[str],
    outputs: list[str],
    wrote_store: engine.EngineIdentity,
    record_path: Path,
    published_store: str | None,
    replaced_archive: str | None,
) -> dict[str, Any]:
    """A phase's register record (`records/register.json` or `completion-register.json`).

    The step-record shape with no command of its own: `inputs` are the records
    it registered, and `replaced_archive` where the release it replaced went (#195).
    """
    return {
        "step": step,
        "store_id": store_id,
        "exit_code": 0,
        "success": True,
        "start_time": at,
        "end_time": at,
        "elapsed_seconds": 0.0,
        "argv": [],
        "planned_argv": [],
        "inputs": inputs,
        "outputs": outputs,
        "opengwasdb_rev": wrote_store.commit,
        "opengwasdb_version": wrote_store.version,
        "opengwasdb_executable": wrote_store.executable,
        "stdout": "",
        "stderr": "",
        "record_path": str(record_path),
        "published_store": published_store,
        "replaced_archive": replaced_archive,
    }


def build_publication_marker(
    *,
    store_id: str,
    archive: Path | None,
    snapshot: Path | None,
    replaced_store: str | None,
    validation_yaml: Path,
    previous_validation: str | None,
    validation_record: Mapping[str, Any],
    register_record: Mapping[str, Any],
    written_at: str,
    identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """`publication.json`: the whole outcome `complete_publication` carries out (#195).

    `identity` is the staged Store's verified `release_id` and fingerprint
    (#627); recovery publishes the staged Store only while it still reports
    them.
    """
    return {
        "identity": dict(identity) if identity is not None else None,
        "store_id": store_id,
        "archive": str(archive) if archive else None,
        "snapshot": str(snapshot) if snapshot else None,
        "replaced_store": replaced_store,
        "bundle_validation": str(validation_yaml.resolve()),
        "previous_validation": previous_validation,
        "validation_yaml": _dump_yaml(dict(validation_record)),
        "register_record": dict(register_record),
        "written_at": written_at,
    }


def begin_publication(marker: Mapping[str, Any], root: Path | str) -> None:
    """Commit to a publication: write its marker, between the transaction's first two boundaries.

    From here a crash is recovered by `complete_publication`; before it, the
    published release is as it was (#195).
    """
    run.fault_boundary("publication-started")
    run.write_record_atomically(dict(marker), paths.publication_marker(str(marker["store_id"]), root=root))
    run.fault_boundary("marker-written")


def _verified_steps(store_id: str, phase: str, root: Path) -> frozenset[str] | None:
    """The steps `phase`'s register record verified: the stems of its `inputs`.

    None when the record is missing or unreadable or lists no inputs: that
    phase cannot say which steps it verified, so none of its planned steps
    may be skipped (every one is required).
    """
    try:
        record = run.read_record(paths.record_path(store_id, REGISTER_STEPS[phase], root=root))
    except ValueError:
        return None
    inputs = record.get("inputs") if isinstance(record, Mapping) else None
    if not isinstance(inputs, list) or not inputs:
        return None
    return frozenset(Path(str(item)).stem for item in inputs)


def verify_publishable(
    b: Bundle,
    phase: str,
    planned_steps: list[Step],
    step_records: Mapping[str, Mapping[str, Any]],
    root: Path,
    staged: Path | None,
) -> dict[str, Any]:
    """The verified identity of the phase's Store, or the reason it may not be registered (#627).

    The Store-producing record ran with the planned `--release-id`, and the
    engine reports that id, the Store id, the Dense Component and the
    completion lineage (`release_identity.verify_candidate`). A `staged`
    Store, about to be published, also needs an id the Store has never
    served (`require_unclaimed`) and, when a gated completion made it, the
    evidence of each stage of its sequence, whose digest then binds the
    publication marker (`require_sequence_evidence`). A corrected rebuild
    (`release_identity.corrects`) binds the engine's digest of its every byte
    to the marker whatever made it, so recovery reads it again.
    """
    store = staged if staged is not None else paths.store_path(b.store_id, root=root)
    producing = [s for s in planned_steps if run.is_store_producing_step(s)]
    if len(producing) != 1:
        raise RegisterError(f"Cannot register {b.store_id}: its {phase} phase has no one Store-producing step")
    record = step_records[producing[0].name]
    try:
        identity = release_identity.verify_candidate(b, phase, store, record)
        if staged is not None:
            release_identity.require_bound_not_imputed(b, planned_steps, step_records, staged)
            digest = release_identity.require_sequence_evidence(planned_steps, step_records, staged)
            if digest is None and release_identity.corrects(b):
                # A corrected rebuild binds its exact bytes too: recovery must
                # not take a same-size change the fingerprint cannot see.
                digest = release_identity.store_digest(staged)
            if digest is not None:
                identity["content_digest"] = digest
            if release_identity.corrects(b):
                identity[release_identity.CORRECTION] = True
            release_identity.require_unclaimed(b, root, identity["release_id"])
    except release_identity.ReleaseIdentityError as exc:
        raise RegisterError(str(exc)) from exc
    return identity


def register_release(
    bundle_input: Bundle | str,
    *,
    registry_root: Path | str | None = None,
    artifact_root: Path | str | None = None,
    force: bool = False,
    publish: bool = True,
    acceptance_commit: str | None = None,
    finalize: bool = True,
    phase: str = BUILD_PHASE,
) -> dict[str, Any]:
    """Assemble validation.yaml, verify executed vs planned argv, publish store, and record register.json.

    Parameters:
        bundle_input: Release Bundle instance or store_id string (e.g. 'OGS-00042').
        registry_root: Optional registry root path (default: stores/).
        artifact_root: Optional artifact root path override.
        force: If True, permit replacing an existing final Store during terminal publication.
            The replaced Store is archived; a completion phase passed it, as a
            forced run's is, archives rather than deletes (#309).
        publish: If True, atomically publish staging store (.partial -> final store).
        acceptance_commit: The commit of the bundle's current validation.yaml
            (`committed_revision`), recorded when that is a candidate record.
        finalize: If False, leave `publication.json` for the caller to remove.
            The entry point does so once Snakemake has finished this job (#195).
        phase: The phase to register. A release that completes its own Store
            registers its `build` phase, then its `completion` phase, which
            replaces the Store the first published without `force`, takes no
            records snapshot, deletes the Store it replaced once the new one
            is in place, and writes `records/completion-register.json`
            (ADR 0037, #309). It registers only over a passing Observed-View
            Check.

    Returns:
        dict containing the assembled validation.yaml data.
    Raises:
        MissingRecordError: If an expected step record is missing.
        StepFailedError: If a step record indicates a failed step.
        ArgvDriftError: If executed argv differs from planned argv.
        ValidateVerdictError: If the validate record carries no `--format json` verdict.
        ObservedViewCheckError: If a completion phase's check record shows no pass.
    """
    if isinstance(bundle_input, str):
        b = bundle.load(bundle_input, registry_root=registry_root)
    else:
        b = bundle_input

    store_id = b.store_id
    paths.require_valid_store_id(store_id)

    # Deployment configuration, not a Build Recipe fact (issue #126).
    resolved_root = (
        Path(artifact_root) if artifact_root is not None else paths.artifact_root()
    )
    staged_registry = None
    if paths.serving_paths_configured():
        resolved_root, staged_registry = paths.staged_roots(artifact_root, registry_root)
        staged_bundle = staged_registry / store_id
        if b.root.resolve() != staged_bundle:
            raise paths.StageIsolationError(f"bundle {b.root} must be at {staged_bundle}")
        paths.require_local_stage_links(staged_bundle, staged_bundle)
        artifacts = paths.store_dir(store_id, root=resolved_root)
        paths.require_stage_release_writes(store_id, resolved_root, staged_registry)
        paths.require_no_serving_aliases((artifacts, staged_bundle))

    if phase not in REGISTER_STEPS:
        raise ValueError(f"Unknown phase {phase!r}; expected one of {sorted(REGISTER_STEPS)}")
    register_step = REGISTER_STEPS[phase]

    marker_p = paths.publication_marker(store_id, root=resolved_root)
    if _exists(marker_p):
        raise run.PublicationPendingError(
            f"Cannot register {store_id}: the publication {marker_p} has not finished; "
            "`pixi run release` completes it first"
        )

    planned = plan(b, artifact_root=resolved_root)
    planned_steps = [step for step in planned if step.phase == phase]
    if not planned_steps:
        raise RegisterError(f"Cannot register {store_id}: its plan has no {phase} phase")
    step_records: dict[str, dict[str, Any]] = {}
    any_resumed = False

    def read(step: Step) -> dict[str, Any] | None:
        """The step's record; None only when there is none. An unreadable one is refused, never read as missing."""
        run.validate_step_name(step.name)
        try:
            return run.read_record(paths.record_path(store_id, step.name, root=resolved_root))
        except ValueError as exc:
            raise RegisterError(f"Cannot register release {store_id}: {exc}") from exc

    def required_record(step: Step) -> dict[str, Any]:
        rec = read(step)
        if rec is None:
            rec_p = paths.record_path(store_id, step.name, root=resolved_root)
            raise MissingRecordError(
                f"Cannot register release {store_id}: missing required execution record for "
                f"step {step.name!r} at {rec_p}"
            )
        return rec

    # The steps of the phases before this one, which their own register
    # verified; the release's elapsed total counts them (ADR 0037). A step the
    # current plan has there, that has no record and that the earlier register
    # did not list among its inputs, was added to the recipe after that phase
    # published (ADR 0044, a `post.*` step): it is skipped, not required (#532).
    earlier_records: dict[str, dict[str, Any]] = {}
    verified: dict[str, frozenset[str] | None] = {}
    for step in planned[: planned.index(planned_steps[0])]:
        if step.phase not in verified:
            verified[step.phase] = _verified_steps(store_id, step.phase, resolved_root)
        said = verified[step.phase]
        if (
            said is not None
            and step.name not in said
            and read(step) is None
        ):
            continue
        earlier_records[step.name] = required_record(step)

    # 1. Load and verify each planned step's record and check argv drift
    for step in planned_steps:
        rec = required_record(step)
        ended = release_identity.record_succeeded(rec)
        if ended is None:
            raise StepFailedError(
                f"Cannot register release {store_id}: the record of step {step.name!r} does not say plainly "
                f"whether it succeeded (success {rec.get('success')!r}, exit code {rec.get('exit_code')!r}); "
                "only `success: true` with exit code 0 is a success (#627)"
            )
        if not ended:
            raise StepFailedError(
                f"Cannot register release {store_id}: step {step.name!r} failed with "
                f"exit code {rec.get('exit_code')}"
            )

        _, is_resumed = check_argv_drift(step, rec, store_id, artifact_root=resolved_root)
        if is_resumed:
            any_resumed = True
        step_records[step.name] = rec
    if phase == COMPLETION_PHASE:
        require_passing_observed_view_check(
            store_id,
            step_records.get(OBSERVED_VIEW_CHECK_STEP),
            paths.record_path(store_id, OBSERVED_VIEW_CHECK_STEP, root=resolved_root),
        )

    # 2. This run's verdict and findings, then its observed measurements
    validate_step = phase_validate_step(planned_steps)
    val_status, val_warnings, val_errors = validate_verdict(step_records.get(validate_step))
    acceptance = acceptance_evidence(b.validation, commit=acceptance_commit)
    # The Store this run publishes: the staged one, which publication renames
    # into place unchanged, or the one already published (#502).
    partial_p = paths.partial_store_path(store_id, root=resolved_root)
    target_p = paths.store_path(store_id, root=resolved_root)
    staged = publish and partial_p.is_dir()
    format_version_unread: list[str] = []
    observed = harvest_observed_measurements(
        planned_steps,
        step_records,
        b,
        is_resumed=any_resumed,
        manifest_path=paths.build_manifest_path(store_id, root=resolved_root),
        earlier_records=earlier_records,
        store_dir=partial_p if staged else target_p,
        unread=format_version_unread,
    )

    # 3. Assemble validation.yaml dictionary
    now_iso = run.utc_timestamp()

    ran = phase_engine(planned_steps, step_records)
    # The validator is the engine that ran `validate`, which a phase may have
    # re-run under a newer engine than wrote its Store (#410).
    validate_record = step_records.get(validate_step)
    validator = recorded_engine(validate_record) if validate_record is not None else ran
    store_status = val_status  # `checks.store` is validate's own verdict
    engine_warning = resolver_mismatch(acceptance, ran)
    if engine_warning is not None:
        val_warnings = [*val_warnings, engine_warning]
        if val_status == "passed":
            val_status = "passed_with_warnings"

    # 4. Publication. Staging a Store is one transaction (#195): once everything
    # is verified, publication.json records the whole outcome, the new and old
    # Validation Records and register.json included, and complete_publication
    # carries it out. A crash at any point leaves the marker, so the next run
    # finishes the job; nothing below raises before the marker without leaving
    # the published release as it was.
    val_yaml_path = b.root / "validation.yaml"
    reg_rec_p = paths.record_path(store_id, register_step, root=resolved_root)
    replacing = staged and _exists(target_p)
    # The completion phase exists to replace the Store its build phase
    # published, so that replacement is no rebuild and takes no `force`.
    if replacing and not force and phase == BUILD_PHASE:
        raise run.StoreExistsError(f"Target store already exists at {target_p}. Set force=True to replace.")
    # The Store's identity agrees with its plan and record wherever there is
    # a Store; before anything is replaced, a staged one also has its producer
    # evidenced and claims no release_id the Store has served (#627).
    identity: dict[str, Any] | None = None
    if staged or target_p.is_dir():
        identity = verify_publishable(
            b, phase, planned_steps, step_records, resolved_root, partial_p if staged else None,
        )
        observed["release_id"] = identity["release_id"]

    archive: Path | None = None
    snapshot: Path | None = None
    replaced_store: str | None = None
    replaced: dict[str, Any] | None = None
    if replacing:
        # The completion phase deletes the Store it replaces: the completed
        # Store holds everything it held (ADR 0037, Decision 3). A forced run
        # archives it, in either phase (#309).
        replaced_store = (
            DELETE_REPLACED_STORE if phase == COMPLETION_PHASE and not force else ARCHIVE_REPLACED_STORE
        )
    if replacing and phase == COMPLETION_PHASE:
        # No records snapshot: the completion phase's records never overwrite
        # the build phase's, so a failed completion leaves them standing, and
        # its own part-finished records with them. The archive takes its own
        # stamp, and the register record of the release it replaces is copied
        # into it.
        replaced_register = paths.record_path(store_id, REGISTER_STEPS[BUILD_PHASE], root=resolved_root)
        if not replaced_register.is_file():
            raise RegisterError(
                f"Cannot replace {store_id}: the Store it completes has no register record at {replaced_register}"
            )
        archive = paths.replaced_dir(store_id, unused_archive_stamp(store_id, resolved_root), root=resolved_root)
        replaced = {"archive": str(archive), "replaced_at": now_iso}
    elif replacing:
        # Replacing archives the old release under replaced/<stamp>/, with the
        # stamp of the forced run's records snapshot, so the two name each other.
        snapshots = run.pending_force_snapshots(store_id, resolved_root)
        if len(snapshots) > 1:
            raise RegisterError(
                f"Cannot replace {store_id}: more than one forced-run records snapshot: "
                + ", ".join(str(p) for p in snapshots)
            )
        snapshot = snapshots[0] if snapshots else None
        stamp = snapshot.name[len(paths.FORCE_SNAPSHOT_PREFIX):] if snapshot else run.utc_stamp()
        archive = paths.replaced_dir(store_id, stamp, root=resolved_root)
        if _exists(archive / target_p.name):
            raise FileExistsError(f"Cannot replace {store_id}: {archive / target_p.name} already exists")
        replaced = {"archive": str(archive), "replaced_at": now_iso}

    if staged or (publish and target_p.is_dir()):
        published_p_str: str | None = str(target_p)
    else:
        published_p_str = None

    # Only this run's findings. The bundle's previous validation.yaml is
    # replaced, never merged: its checks, warnings, errors and reports describe
    # another run, and republishing them under this run's validated_at is the
    # wrong answer that looks right (#195). Phase B acceptance evidence survives
    # only in its own labelled `acceptance` block.
    validation_data = build_validation_record(
        status=val_status,
        checks_store=store_status,
        validated_at=now_iso,
        validator=validator,
        wrote_store=ran,
        engines=phase_engines(planned_steps, step_records),
        observed=observed,
        warnings=val_warnings,
        errors=val_errors,
        acceptance=acceptance,
        replaced=replaced,
    )
    register_result = build_register_record(
        step=register_step,
        store_id=store_id,
        at=now_iso,
        inputs=[str(paths.record_path(store_id, s.name, root=resolved_root)) for s in planned_steps],
        outputs=[str(val_yaml_path)],
        wrote_store=ran,
        record_path=reg_rec_p,
        published_store=published_p_str,
        replaced_archive=str(archive) if archive else None,
    )
    if format_version_unread:
        # `info` could not name the Store's format, so `observed.format_version`
        # is null; the reason is kept here (#512).
        register_result["format_version_unread"] = format_version_unread[0]

    if staged:
        run._preflight_paths(store_id, resolved_root)
        val_rec = step_records.get(validate_step)
        if not val_rec or not val_rec.get("success") or val_rec.get("exit_code") != 0:
            raise RegisterError(
                f"Cannot publish {store_id}: missing successful {validate_step!r} record in records/."
            )
        marker = build_publication_marker(
            store_id=store_id,
            archive=archive,
            snapshot=snapshot,
            replaced_store=replaced_store,
            validation_yaml=val_yaml_path,
            previous_validation=(
                val_yaml_path.read_text(encoding="utf-8") if replacing and val_yaml_path.is_file() else None
            ),
            validation_record=validation_data,
            register_record=register_result,
            written_at=now_iso,
            identity=identity,
        )
        begin_publication(marker, resolved_root)
        complete_publication(store_id, resolved_root, finalize=finalize, staged_registry=staged_registry,
                             by=BY_OWN_RUN)
        return validation_data

    # Nothing staged: write the record beside whatever is (or is not) published.
    _write_yaml_atomically(validation_data, val_yaml_path)
    run.write_record_atomically(register_result, reg_rec_p)

    return validation_data


__all__ = [
    "BUILD_ENVIRONMENT_FIELDS",
    "OBSERVED_FIELDS",
    "RHO_STEP",
    "STORE_FACT_FIELDS",
    "CLUMP_STEP",
    "clump_facts",
    "RSID_CONFLICT_FIELDS",
    "VALIDATOR_NAME",
    "ArgvDriftError",
    "AssociationCoverageMismatchError",
    "MissingRecordError",
    "ObservedViewCheckError",
    "PUBLICATION_BOUNDARIES",
    "PublicationError",
    "RegisterError",
    "StepFailedError",
    "ValidateVerdictError",
    "acceptance_evidence",
    "check_argv_drift",
    "committed_revision",
    "begin_publication",
    "build_publication_marker",
    "build_register_record",
    "build_validation_record",
    "complete_publication",
    "same_id_addition",
    "BY_OPERATOR",
    "BY_OWN_RUN",
    "BY_ROUTE",
    "CorrectionPendingError",
    "awaiting_operator",
    "written_by_run",
    "engines_of",
    "load_publication_marker",
    "phase_validate_step",
    "recorded_engine",
    "unused_archive_stamp",
    "validator_version",
    "write_text_atomically",
    "finish_build_phase_publication",
    "forced_completion",
    "harvest_observed_measurements",
    "read_format_version",
    "store_facts",
    "normalize_executed_argv_for_staging",
    "normalize_executed_argv_for_variant_reference",
    "publication_register_step",
    "register_release",
    "remove_publication_marker",
    "require_passing_observed_view_check",
    "validate_verdict",
]
