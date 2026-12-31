"""Publish a rewritten Store Release through the registry (#533, ADR 0043).

`opengwasdb rewrite-release` derives a new format-0.3.0 Store Release from a
published 0.2.x one and stages it beside it, `<id>/store.opengwasdb.0.3.0`,
leaving the published release untouched. A Dense release before 0.2.3 is
converted (`--convert-legacy`, opengwas/opengwasdb#492): what a rebuild alone
can fix is recorded in its manifest's `provenance.converted_from` as validator
rule names, and `validate` reports exactly those rules as warnings. Owner
rulings require each rewrite to be published under the registry's rules,
replacing the 0.2.x release (#499, 24 Nov 2026; #520, 25 Nov 2026).

    pixi run publish-rewrite OGS-00015 \\
        --staged /data/opengwasdb/stores/OGS-00015/store.opengwasdb.0.3.0 \\
        --evidence <run>/logs/convert/OGS-00015

One call, under the release's run lock:

1. finishes a publication of a rewrite that a crash left
   (`register.complete_publication`), and does nothing when this staged
   release is already the published one;
2. refuses, before writing anything: what a killed run or an unfinished
   completion left beside the Store, a staged release that is missing, not
   0.3.0 or not this Store, evidence that does not show the rewrite of this
   published Store to this staged path exiting 0, a published Store or engine
   install that changed after the rewrite started, and a runtime that is not
   the locked engine (`runtime.verify_runtime_for_releases`);
3. copies `records/` to a forced run's snapshot (`run.snapshot_records`),
   moves the staged release to `store.opengwasdb.partial`, records the rewrite
   as the `rewrite-release` step from the operator's evidence, and runs the
   recipe's planned `validate` step on it (`run.execute_step`). The rewrite
   validated its release too, but prints only errors and keeps no verdict;
4. refuses any validation error, and any warning that is neither a deviation
   the conversion records nor one the replaced Validation Record carried
   unchanged (its exact message, once per recorded copy). A deviation is
   accepted only from a `--convert-legacy` rewrite, only under one of the four
   rules a conversion records, and only when its message ends in the note
   `Rule.finding` appends to a recorded deviation: a rule's unrecorded
   finding can be a plain warning (`variant_table.lifted_contig`'s "not
   judged"), so the rule alone proves nothing. A deviation rule is never
   carried;
5. writes `publication.json` (`register.begin_publication`) and hands it to
   `register.complete_publication`, so the old Store is archived under
   `replaced/<UTC>/` with its records and Validation Record.

Until the marker exists, any failure (a refusal, an error, Ctrl-C, SIGTERM)
puts `records/` and the staged release back as they were; from then on,
recovery is the marker's. The registry reads the Stores only through
`opengwasdb info --format json` and `validate --format json` (ADR 0023):
`provenance.converted_from` is not read, the validator's findings are the
record of it.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shlex
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from ogstores import bundle, engine, paths, register, release_identity, run, runtime, staged_publication
from ogstores.plan import BUILD_PHASE, COMPLETION_PHASE, REGISTER_STEPS, Step, plan
from ogstores.store_info import store_info
from ogstores.store_size import store_size_on_disk

#: `opengwasdb rewrite-release`: the command the evidence must show, and the step it is recorded as.
REWRITE_STEP: str = run.REWRITE_RELEASE_STEP
CONVERT_LEGACY_FLAG: str = "--convert-legacy"

#: The output of the legacy engine rewrite (ADR 0043). The release-build
#: runtime guard controls source rebuilds, which can use a newer format.
REWRITE_TARGET_FORMAT: str = "0.3.0"

#: The rules a `--convert-legacy` conversion can record as deviations (opengwasdb
#: `legacy_conversion.DEVIATION_RULES`, #492, #504). A rule the engine adds
#: later is refused here until it is listed: the safe direction for a copy to
#: drift. A warning under one is a deviation only when its message carries the
#: conversion's note (`CONVERSION_NOTE`): a rule's unrecorded finding can be a
#: warning of its own (`variant_table.lifted_contig`'s "not judged").
DEVIATION_RULES: frozenset[str] = frozenset({
    "variant_table.indel_order",
    "variant_table.lifted_contig",
    "variant_table.source_alid",
    "side_tables.se_exceptions_rounded",
})

#: The note `Rule.finding` appends, in brackets, to a finding it lowers to a
#: recorded deviation (opengwasdb `validation/rule.py`, `_converted_deviations`):
#: `[<_NOTE_HEAD><source format_version> (release <source release_id>)<_NOTE_TAIL>]`.
_NOTE_HEAD = (
    "a deviation recorded by ogdb rewrite-release --convert-legacy, which converted "
    "this release from format_version "
)
_NOTE_TAIL = "); a rebuild from source fixes it]"


def carries_conversion_note(message: str) -> bool:
    """Whether `message` ends in the note a recorded deviation's finding carries, exactly."""
    head, marker, rest = message.rpartition(" [" + _NOTE_HEAD)
    version, mid, release = rest.partition(" (release ")
    return bool(head and marker and version and mid and release.endswith(_NOTE_TAIL) and len(release) > len(_NOTE_TAIL))

@dataclass(frozen=True)
class LegacyWarning:
    """A rule the engine added after releases were built, whose warning on such a release is accepted."""

    rule: str
    ticket: str
    why: str
    #: How the route knows the release was built before the rule (the owner's 28 Nov 2026 ruling, https://github.com/opengwas/opengwasdb-stores/issues/563#issuecomment-7243082291).
    decided_by: str


#: The only warnings a rewrite of an older release accepts without the replaced record carrying them,
#: and only on a release built before the rule existed. One named list: a rule joins it by an edit
#: here and a ruling, never silently (`tests/publish-rewrite` pins its contents). The registry reads
#: a Store only through `info` and `validate` (ADR 0023), so each rule's own engine test, which the
#: validator ran on the staged release, is the evidence; a rewrite keeps what it cannot change.
LEGACY_WARNINGS: tuple[LegacyWarning, ...] = (
    LegacyWarning(
        "effect_consistency.unchecked", "opengwasdb#510",
        "the release was built before builds checked each stored z against its source's p-value",
        "the engine's own test, run by `validate` on the staged release: none of the five "
        "effect_consistency* columns is in analyses.tsv, and a rewrite keeps them absent. The "
        "replaced record's engine version is not used: #510 moved no format_version and no released "
        "engine version marks it",
    ),
    LegacyWarning(
        "completion.ld_panel_unrecorded", "opengwasdb#327",
        "the release's completion was written before it recorded the LD panel it read",
        "the engine's own test, run by `validate` on the staged release: none of the four #327 panel "
        "fields is in provenance.completion, and a rewrite keeps them absent. The replaced record's "
        "engine version is not used: #327 moved no format_version and no released engine version marks it",
    ),
    LegacyWarning(
        "hybrid.overflow_associated", "opengwasdb#257",
        "the release was built before a Hybrid build dropped off-panel variants holding no association",
        "the route's source is a release of the 0.2 series (`SOURCE_FORMAT_SERIES`, refused otherwise), "
        "written by an engine that wrote 0.2, which predates #257 (unreleased, on the 0.3 line). The "
        "engine itself says an older release cannot be told apart, and the replaced record's engine "
        "version (`build_environment.opengwasdb_version`) names no #257 boundary to compare with, so "
        "it is not used; this is a judgement the list records, not a test on the release",
    ),
)
LEGACY_RULES: dict[str, LegacyWarning] = {entry.rule: entry for entry in LEGACY_WARNINGS}
LEGACY_STATUS = "legacy, accepted"


def accept_legacy(
    unrecorded: list[Mapping[str, str]], accepted: Any = None
) -> tuple[list[dict[str, str]], list[Mapping[str, str]]]:
    """The listed legacy warnings among `unrecorded`, as record entries, and the warnings still refused.

    `accepted` limits the rules to those a publication already recorded (a republication
    of a rewritten Store); None accepts every listed rule (the publication itself).
    """
    allowed = LEGACY_RULES.keys() if accepted is None else (
        {r for r in accepted if isinstance(r, str)} & LEGACY_RULES.keys()
    )
    legacy: list[dict[str, str]] = []
    refused: list[Mapping[str, str]] = []
    for item in unrecorded:
        entry = LEGACY_RULES.get(item["rule"])
        if entry is not None and item["rule"] in allowed:
            legacy.append({
                "rule": entry.rule, "ticket": entry.ticket, "status": LEGACY_STATUS,
                "why": entry.why, "decided_by": entry.decided_by, "message": item["message"],
            })
        else:
            refused.append(item)
    return legacy, refused


#: A release `rewrite-release` reads is of the 0.2 series (0.2.3, or 0.2.0-0.2.2 converted).
SOURCE_FORMAT_SERIES: str = "0.2."

#: The files of the operator's evidence, `<prefix>.<suffix>`, as #525's queue script writes them.
EVIDENCE_SUFFIXES: tuple[str, ...] = ("cmd", "log", "time", "start", "end", "exit")

# `<command> (budget <N>s)`: the queue script notes its `timeout` budget after the command.
_BUDGET = re.compile(r"\A(?P<command>.*?)(?: \(budget (?P<budget>\d+)s\))?\Z", re.DOTALL)
_TIMED = re.compile(r'^\s*Command being timed: "(?P<command>.*)"\s*$', re.MULTILINE)
_PEAK_RSS = re.compile(r"^\s*Maximum resident set size \(kbytes\): (?P<kb>\d+)\s*$", re.MULTILINE)
_TIME_EXIT = re.compile(r"^\s*Exit status: (?P<code>-?\d+)\s*$", re.MULTILINE)

#: How many errors or warnings a refusal names.
_SHOWN = 10


class RewritePublicationRefused(register.RegisterError):
    """A rewritten release this route will not publish; the published release is as it was."""


@dataclass(frozen=True)
class RewriteEvidence:
    """What the operator's evidence says the rewrite was: one run of `rewrite-release`."""

    prefix: Path
    argv: list[str]
    budget_seconds: int | None
    start: datetime.datetime
    end: datetime.datetime
    start_time: str
    end_time: str
    exit_code: int
    peak_rss_kb: int
    log: str

    @property
    def executable(self) -> str:
        return self.argv[0]

    @property
    def source(self) -> Path:
        return Path(self.argv[2])

    @property
    def destination(self) -> Path:
        return Path(self.argv[3])

    @property
    def convert_legacy(self) -> bool:
        return CONVERT_LEGACY_FLAG in self.argv[4:]

    @property
    def elapsed_seconds(self) -> float:
        return (self.end - self.start).total_seconds()

    def path(self, suffix: str) -> Path:
        return self.prefix.with_name(f"{self.prefix.name}.{suffix}")


def _utc(text: str, where: Path) -> datetime.datetime:
    try:
        value = datetime.datetime.fromisoformat(text.strip())
    except ValueError as exc:
        raise RewritePublicationRefused(f"{where} holds {text.strip()!r}, not a UTC time") from exc
    if value.tzinfo is None:
        raise RewritePublicationRefused(f"{where} holds {text.strip()!r}, with no time zone")
    return value


def read_evidence(prefix: Path | str) -> RewriteEvidence:
    """Read the operator's evidence of one `rewrite-release` run, refusing any it cannot trust.

    `<prefix>.cmd` is the command, optionally followed by ` (budget <N>s)`;
    `.log` its stdout and stderr; `.time` its `/usr/bin/time -v` report, whose
    timed command must end with exactly that command and whose exit status must
    be `.exit`'s; `.start` and `.end` its UTC start and end. Every file is read
    as UTF-8 exactly: evidence is not repaired.
    """
    prefix = Path(prefix)

    def text(suffix: str) -> str:
        path = prefix.with_name(f"{prefix.name}.{suffix}")
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RewritePublicationRefused(f"the rewrite's evidence {path} cannot be read: {exc}") from exc

    texts = {suffix: text(suffix) for suffix in EVIDENCE_SUFFIXES}
    cmd_p, time_p = prefix.with_name(f"{prefix.name}.cmd"), prefix.with_name(f"{prefix.name}.time")
    match = _BUDGET.match(texts["cmd"].strip())
    assert match is not None  # the pattern matches any text
    command = match.group("command")
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise RewritePublicationRefused(f"{cmd_p} is not one shell command: {exc}: {command!r}") from exc
    if len(argv) < 4 or argv[1] != REWRITE_STEP:
        raise RewritePublicationRefused(
            f"{cmd_p} is {command!r}, not `<opengwasdb> {REWRITE_STEP} SOURCE DESTINATION ...`"
        )
    timed = _TIMED.findall(texts["time"])
    if len(timed) != 1 or not (timed[0] == command or timed[0].endswith(" " + command)):
        raise RewritePublicationRefused(
            f"{time_p} does not time {cmd_p}'s command: its `Command being timed` is "
            f"{timed!r}, which does not end with {command!r}"
        )
    rss = _PEAK_RSS.findall(texts["time"])
    time_exit = _TIME_EXIT.findall(texts["time"])
    if len(rss) != 1 or len(time_exit) != 1:
        raise RewritePublicationRefused(
            f"{time_p} is not one `/usr/bin/time -v` report: it needs one `Maximum resident set "
            "size (kbytes)` and one `Exit status` line"
        )
    exit_text = texts["exit"].strip()
    if not re.fullmatch(r"-?\d+", exit_text):
        raise RewritePublicationRefused(f"{prefix}.exit holds {exit_text!r}, not an exit code")
    exit_code = int(exit_text)
    if int(time_exit[0]) != exit_code:
        raise RewritePublicationRefused(
            f"{prefix}.exit says {exit_code} but {time_p} says the command exited {time_exit[0]}"
        )
    start = _utc(texts["start"], prefix.with_name(f"{prefix.name}.start"))
    end = _utc(texts["end"], prefix.with_name(f"{prefix.name}.end"))
    if end < start:
        raise RewritePublicationRefused(f"{prefix}.end is before {prefix}.start")
    return RewriteEvidence(
        prefix=prefix,
        argv=argv,
        budget_seconds=int(match.group("budget")) if match.group("budget") else None,
        start=start,
        end=end,
        start_time=texts["start"].strip(),
        end_time=texts["end"].strip(),
        exit_code=exit_code,
        peak_rss_kb=int(rss[0]),
        log=texts["log"],
    )


def _info(path: Path, what: str, fingerprint: bool = False) -> dict[str, Any]:
    try:
        return store_info(path, fingerprint=fingerprint)
    except (OSError, ValueError) as exc:
        raise RewritePublicationRefused(f"`opengwasdb info` cannot read the {what} at {path}: {exc}") from exc


def _field(info: Mapping[str, Any], key: str, what: str) -> str:
    """A non-empty string `info` reported; an absent one is refused, never compared as equal."""
    value = info.get(key)
    if not isinstance(value, str) or not value:
        raise RewritePublicationRefused(f"`opengwasdb info` reports no {key} for the {what}")
    return value


def _record(path: Path) -> dict[str, Any] | None:
    try:
        return run.read_record(path)
    except ValueError as exc:
        raise RewritePublicationRefused(str(exc)) from exc


def _publishing_phase(store_id: str, root: Path) -> str:
    """The phase whose register record describes the published Store (ADR 0037).

    A release that completed its own Store holds `records/completion-register.json`;
    the rewrite replaces what that phase published, so it writes that record and
    leaves the build phase's as it is.
    """
    completion = paths.record_path(store_id, REGISTER_STEPS[COMPLETION_PHASE], root=root)
    return COMPLETION_PHASE if os.path.lexists(completion) else BUILD_PHASE


def _finish_own_publication(store_id: str, root: Path) -> None:
    """Finish a publication of a rewrite that a crash left; refuse any other pending one.

    A marker a register job left is the entry point's to finish: it also clears
    Snakemake's mark that the killed job's record is incomplete
    (`release.finish_publication`), which this command cannot.
    """
    marker = register.load_publication_marker(store_id, root)
    if marker is None:
        return
    record = marker.get("register_record")
    if not (isinstance(record, Mapping) and isinstance(record.get("rewrite"), Mapping)):
        raise RewritePublicationRefused(
            f"{paths.publication_marker(store_id, root=root)} is a pending publication of another "
            f"run; `pixi run release {store_id}` finishes it first"
        )
    register.complete_publication(store_id, root)
    print(f"publish-rewrite: finished the interrupted publication of {store_id}")


def _already_published(store_id: str, staged: Path, root: Path) -> bool:
    """Whether this staged release was published by an earlier call and is the published Store."""
    if os.path.lexists(staged):
        return False
    record = _record(paths.record_path(store_id, REGISTER_STEPS[_publishing_phase(store_id, root)], root=root))
    rewrite = (record or {}).get("rewrite")
    if not isinstance(rewrite, Mapping) or rewrite.get("staged") != str(staged):
        return False
    published = _info(paths.store_path(store_id, root=root), "published Store")
    return _field(published, "release_id", "published Store") == rewrite.get("release_id")


def _refuse_unpublishable(
    b: bundle.Bundle, staged: Path, evidence: RewriteEvidence, root: Path, register_record_p: Path
) -> tuple[dict[str, Any], dict[str, Any], engine.EngineIdentity]:
    """Everything checked before anything is written; returns both releases' `info` and the engine."""
    store_id = b.store_id
    store_dir = paths.store_dir(store_id, root=root)
    store_p = paths.store_path(store_id, root=root)
    if staged.parent != store_dir or staged.name in {
        store_p.name,
        paths.partial_store_path(store_id, root=root).name,
        paths.backup_store_path(store_id, root=root).name,
    }:
        raise RewritePublicationRefused(
            f"{staged} is not a staged release of {store_id}: one is a directory of its own "
            f"beside the published Store, in {store_dir}, so publishing it is a rename"
        )
    if not store_p.is_dir():
        raise RewritePublicationRefused(f"{store_id} has no published Store at {store_p} to replace")
    if evidence.exit_code != 0:
        raise RewritePublicationRefused(
            f"the rewrite exited {evidence.exit_code} ({evidence.path('exit')}); only a rewrite "
            "that exited 0 published a release"
        )
    if evidence.source.resolve() != store_p.resolve() or evidence.destination.resolve() != staged.resolve():
        raise RewritePublicationRefused(
            f"the rewrite ({evidence.path('cmd')}) read {evidence.source} and wrote {evidence.destination}, "
            f"not the published Store {store_p} and the staged release {staged}"
        )
    # A path is not a release: the Store the rewrite read must still be the one there.
    started = evidence.start.timestamp()
    for changed, what in ((store_p, "published Store"), (register_record_p, "register record")):
        if changed.stat().st_mtime > started:
            raise RewritePublicationRefused(
                f"the {what} {changed} changed after the rewrite started ({evidence.start_time}), "
                "so the release it read may not be the one published now"
            )
    identity = engine.identify(evidence.executable)
    if not engine.is_exact_commit_hash(identity.commit):
        raise RewritePublicationRefused(
            f"the rewrite's engine {evidence.executable} names no exact commit in its install, so "
            "the record could not say which engine wrote the release"
        )
    # `info` does not name the engine that wrote a release, so the install must
    # be the one that ran: not reinstalled since the rewrite started.
    install = engine.executable_install_record(evidence.executable)
    if install is None or install.stat().st_mtime > started:
        raise RewritePublicationRefused(
            f"the rewrite's engine install ({install or evidence.executable}) was written after the "
            f"rewrite started ({evidence.start_time}), so its commit {identity.commit} may not be "
            "the engine that ran"
        )
    # Each `info` starts the engine (about 2 s), so the two are asked side by side.
    with ThreadPoolExecutor(max_workers=2) as pool:
        published, candidate = pool.map(
            _info, (store_p, staged), ("published Store", "staged release"), (False, True),
        )
    candidate_format = _field(candidate, "format_version", "staged release")
    if candidate_format != REWRITE_TARGET_FORMAT:
        raise RewritePublicationRefused(
            f"the staged release {staged} is format {candidate_format!r}; only a "
            f"{REWRITE_TARGET_FORMAT} release is published over a rewritten one"
        )
    published_format = _field(published, "format_version", "published Store")
    if not published_format.startswith(SOURCE_FORMAT_SERIES):
        raise RewritePublicationRefused(
            f"the published Store {store_p} is format {published_format!r}, which "
            f"`{REWRITE_STEP}` does not read: it rewrites a {SOURCE_FORMAT_SERIES}x release"
        )
    for what, info in (("staged release", candidate), ("published Store", published)):
        if _field(info, "store_id", what) != store_id:
            raise RewritePublicationRefused(
                f"the {what} names Store {info['store_id']!r}, not {store_id}; a rewrite keeps its source's"
            )
    if _field(candidate, "release_id", "staged release") == _field(published, "release_id", "published Store"):
        raise RewritePublicationRefused(
            f"the staged release's release_id is {candidate['release_id']!r}, the published "
            "Store's; a rewrite is a new release"
        )
    # Nor any release_id the Store served before, archived ones included (#627).
    if release_identity.identity_of(candidate) is None:
        raise RewritePublicationRefused(f"`opengwasdb info` reports no fingerprint for the staged release {staged}")
    try:
        release_identity.require_unclaimed(b, root, candidate["release_id"])
    except release_identity.ReleaseIdentityError as exc:
        raise RewritePublicationRefused(str(exc)) from exc
    return published, candidate, identity


def _validate_step(b: bundle.Bundle, phase: str, root: Path) -> Step:
    """The recipe's planned `validate` step of the publishing phase, with its declared workers."""
    phase_steps = [step for step in plan(b, artifact_root=root) if step.phase == phase]
    name = register.phase_validate_step(phase_steps)
    for step in phase_steps:
        if step.name == name:
            return step
    raise RewritePublicationRefused(
        f"{b.store_id}'s Build Recipe plans no {name!r} step in its {phase} phase, so there is "
        "no verdict to publish the rewrite on"
    )


def judge_findings(
    findings: list[Mapping[str, str]],
    *,
    convert_legacy: bool,
    replaced_warnings: Any = None,
) -> tuple[list[str], list[str], list[Mapping[str, str]]]:
    """The deviations the warnings are, the warnings carried, and the warnings that are neither.

    A warning is a recorded deviation only on a `--convert-legacy` rewrite,
    under one of `DEVIATION_RULES`, and with the conversion's note on its
    message (`carries_conversion_note`). A warning under any other rule is
    carried when the replaced Validation Record holds it unchanged: its
    `message` is exact text equal to one of the record's `warnings` (a 0.2.x
    record keeps no rule or target, only that text). A deviation rule is never
    carried, so a 0.2.3 rewrite, or a conversion's deviation-rule warning
    without the note, is refused even if its text was recorded. Each
    recorded warning carries one finding, so a warning that fired twice where
    the record has it once is not carried (#533, the owner's 25 Nov 2026
    ruling). `replaced_warnings` is the record's raw `warnings` value: a list
    of strings is used as it is, anything else is empty.
    """
    deviations: set[str] = set()
    carried: list[str] = []
    unrecorded: list[Mapping[str, str]] = []
    available = [w for w in replaced_warnings if isinstance(w, str)] if isinstance(replaced_warnings, list) else []
    for item in findings:
        if item["severity"] != "warning":
            continue
        if convert_legacy and item["rule"] in DEVIATION_RULES and carries_conversion_note(item["message"]):
            deviations.add(item["rule"])
        elif item["rule"] not in DEVIATION_RULES and item["message"] in available:
            available.remove(item["message"])
            carried.append(item["message"])
        else:
            unrecorded.append(item)
    return sorted(deviations), carried, unrecorded


def _listed(items: list[str]) -> str:
    shown = "\n  ".join(items[:_SHOWN])
    more = f"\n  ... and {len(items) - _SHOWN} more" if len(items) > _SHOWN else ""
    return f"\n  {shown}{more}"


def _refuse_failed_validation(record: Mapping[str, Any] | None) -> None:
    """Refuse a validate step that did not exit 0, naming its errors.

    A failed step's output may be captured twice (`run.execute_step` drains the
    process group), so its verdict is the first JSON object on stdout, as the
    Observed-View Check's is read; `register.validate_verdict` reads only a
    passing one exactly.
    """
    if record is None:
        raise RewritePublicationRefused("the validate step left no record")
    if record.get("exit_code") == 0 and record.get("success") is True:
        return
    try:
        payload = run.first_json_object(str(record.get("stdout") or ""))
    except ValueError:
        payload = {}
    findings = payload.get(register.VALIDATE_FINDINGS_KEY) or []
    errors = [
        f"{item.get('rule')}: {item.get('message')}"
        for item in findings
        if isinstance(item, Mapping) and item.get("severity") == "error"
    ] or [str(error) for error in payload.get("errors") or []]
    if not errors:
        errors = [str(record.get("stderr") or "").strip()[-2000:] or "(it printed no verdict)"]
    raise RewritePublicationRefused(
        f"the staged release fails validation: `{' '.join(map(str, record.get('argv') or []))}` "
        f"exited {record.get('exit_code')} with {len(errors)} error(s):" + _listed(errors)
    )


def _judge_validation(
    record: Mapping[str, Any] | None, *, convert_legacy: bool, replaced_warnings: list[str]
) -> tuple[str, list[str], list[str], list[str], list[dict[str, str]]]:
    """This run's verdict and warnings, the deviations, carried and legacy warnings they are; refuses anything else."""
    _refuse_failed_validation(record)
    status, warnings, _errors = register.validate_verdict(dict(record or {}))
    findings = json.loads(str((record or {}).get("stdout"))).get(register.VALIDATE_FINDINGS_KEY)
    if warnings and findings is None:
        raise RewritePublicationRefused(
            "the validator printed warnings without `findings`, so no warning can be told to "
            "be a recorded deviation"
        )
    deviations, carried, unrecorded = judge_findings(
        findings or [], convert_legacy=convert_legacy, replaced_warnings=replaced_warnings
    )
    legacy, unrecorded = accept_legacy(unrecorded)
    if unrecorded:
        accepts = ", ".join(sorted(DEVIATION_RULES)) if convert_legacy else "none"
        accepts += "; legacy: " + ", ".join(LEGACY_RULES)
        what = "a --convert-legacy conversion's" if convert_legacy else "a 0.2.3 rewrite's"
        raise RewritePublicationRefused(
            f"the staged release has {len(unrecorded)} warning(s) that are not a deviation "
            f"{what} record accepts ({accepts}) and that the replaced Validation Record does not "
            "carry unchanged:"
            + _listed([f"{f['rule']}: {f['message']}" for f in unrecorded])
        )
    return status, warnings, deviations, carried, legacy


def _observed(
    previous: Mapping[str, Any] | None,
    *,
    format_version: str,
    completion_state: str,
    release_id: str,
    store_bytes: int,
    status: str,
    convert_legacy: bool,
    elapsed: list[float],
) -> dict[str, Any]:
    """The rewritten release's `observed` block (ADR 0043).

    The rewrite answers every question its source does (the engine's digest
    proof refuses it otherwise), so what the build reported about the data is
    carried from the replaced Validation Record. Measured anew: the format and
    the completion state (`info`), the size on disk (a stat) and the verdict.
    A carried `completion_state` that disagrees with the measured one is
    refused; a record written before #307 carries none (#525). `build_elapsed_s` is
    the schema's sum of step times: the replaced release's, the rewrite's and
    this validation's, or null when the replaced one is unknown. A conversion
    masks every association whose SE is above 65,504, so the counts the build
    reported no longer describe it and nothing reports the new ones: `null`.
    """
    carried = dict(previous) if isinstance(previous, Mapping) else {}
    observed: dict[str, Any] = {field: carried.get(field) for field in register.OBSERVED_FIELDS}
    observed.update({key: value for key, value in carried.items() if key not in observed})
    observed["format_version"] = format_version
    carried_state = carried.get("completion_state")
    if carried_state is not None and carried_state != completion_state:
        raise RewritePublicationRefused(
            f"the replaced Validation Record carries observed.completion_state {carried_state!r} but "
            f"`opengwasdb info` reports {completion_state!r} for the staged release; a rewrite "
            "keeps its source's state"
        )
    observed["completion_state"] = completion_state
    # The rewrite is a new release under its own release_id, as `info` reports it (#627).
    observed["release_id"] = release_id
    observed["store_bytes"] = store_bytes
    observed["validate_status"] = status
    before = carried.get("build_elapsed_s")
    observed["build_elapsed_s"] = (
        round(float(before) + sum(elapsed), 3) if isinstance(before, (int, float)) and not isinstance(before, bool) else None
    )
    if convert_legacy:
        observed["n_associations"] = None
        observed["n_top_hits"] = None
    return observed


def _rewrite_record(
    store_id: str, root: Path, evidence: RewriteEvidence, identity: engine.EngineIdentity, staged: Path
) -> dict[str, Any]:
    """The `rewrite-release` step record: a `run.StepResult` from the evidence, and what the evidence adds."""
    result = run.StepResult(
        step=REWRITE_STEP,
        store_id=store_id,
        exit_code=evidence.exit_code,
        success=evidence.exit_code == 0,
        start_time=evidence.start_time,
        end_time=evidence.end_time,
        elapsed_seconds=evidence.elapsed_seconds,
        argv=list(evidence.argv),
        planned_argv=list(evidence.argv),
        inputs=[str(evidence.source)],
        outputs=[str(staged)],
        opengwasdb_rev=identity.commit,
        opengwasdb_version=identity.version,
        opengwasdb_executable=identity.executable,
        stdout=evidence.log,
        stderr="",
        record_path=str(paths.record_path(store_id, REWRITE_STEP, root=root)),
    )
    return {
        **result.to_dict(),
        "peak_rss_kb": evidence.peak_rss_kb,
        "budget_seconds": evidence.budget_seconds,
        "log_path": str(evidence.path("log")),
        "evidence": {suffix: str(evidence.path(suffix)) for suffix in EVIDENCE_SUFFIXES},
    }


@dataclass(frozen=True)
class _Publication:
    """What one call publishes, verified before any write."""

    bundle: bundle.Bundle
    root: Path
    staged: Path
    evidence: RewriteEvidence
    identity: engine.EngineIdentity
    published: dict[str, Any]
    candidate: dict[str, Any]
    phase: str
    replaced_register: dict[str, Any]
    validate_step: Step
    stamp: str


def _assemble(
    p: _Publication,
    validate_record: Mapping[str, Any],
    status: str,
    warnings: list[str],
    deviations: list[str],
    carried: list[str],
    legacy: list[dict[str, str]],
    snapshot: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The new Validation Record and `publication.json`, through `register`'s builders."""
    store_id, root = p.bundle.store_id, p.root
    now = run.utc_timestamp()
    rewrite_p = paths.record_path(store_id, REWRITE_STEP, root=root)
    rewrite_record = run.read_record(rewrite_p) or {}
    previous = p.bundle.validation if isinstance(p.bundle.validation, Mapping) else {}
    rewrite = {
        "record": str(rewrite_p),
        "staged": str(p.staged),
        "command": list(p.evidence.argv),
        "convert_legacy": p.evidence.convert_legacy,
        "release_id": p.candidate["release_id"],
        "format_version": p.candidate["format_version"],
        "source_release_id": p.published["release_id"],
        "source_format_version": p.published["format_version"],
        "deviations": list(deviations),
        "carried_warnings": list(carried),
        "legacy_warnings": list(legacy),
    }
    inputs = [str(path) for path in p.replaced_register["inputs"]]
    if str(rewrite_p) not in inputs:
        inputs.append(str(rewrite_p))
    validation, marker = staged_publication.republication(
        b=p.bundle,
        root=root,
        phase=p.phase,
        stamp=p.stamp,
        snapshot=snapshot,
        now=now,
        status=status,
        warnings=list(warnings),
        validator=register.recorded_engine(validate_record),
        wrote_store=p.identity,
        engines=register.engines_of([(REWRITE_STEP, rewrite_record), (p.validate_step.name, validate_record)]),
        observed=_observed(
            previous.get("observed"),
            format_version=p.candidate["format_version"],
            completion_state=_field(p.candidate, "completion_state", "staged release"),
            release_id=_field(p.candidate, "release_id", "staged release"),
            store_bytes=store_size_on_disk(paths.partial_store_path(store_id, root=root)),
            status=status,
            convert_legacy=p.evidence.convert_legacy,
            elapsed=[p.evidence.elapsed_seconds, float(validate_record.get("elapsed_seconds") or 0.0)],
        ),
        inputs=inputs,
        blocks={"rewrite": rewrite},
    )
    # Recovery publishes the staged release only while it is this one (#627).
    marker["identity"] = release_identity.identity_of(p.candidate)
    return validation, marker


def _prepare(
    b: bundle.Bundle, staged: Path, evidence_prefix: Path | str, root: Path, lock: Path | None
) -> _Publication:
    """Every check before the first write (module docstring, step 2)."""
    store_id = b.store_id
    staged_publication.refuse_leftovers(
        store_id, root, RewritePublicationRefused, staged=staged, action="publishing a rewrite"
    )
    if not staged.is_dir() or staged.is_symlink():
        raise RewritePublicationRefused(f"there is no staged release at {staged}: nothing to publish")
    evidence = read_evidence(evidence_prefix)
    phase = _publishing_phase(store_id, root)
    register_record_p = paths.record_path(store_id, REGISTER_STEPS[phase], root=root)
    replaced_register = _record(register_record_p)
    if replaced_register is None:
        raise RewritePublicationRefused(
            f"{store_id} has no {register_record_p.name} for the release it would replace"
        )
    inputs = replaced_register.get("inputs")
    if not isinstance(inputs, list) or not inputs or not all(isinstance(i, str) for i in inputs):
        raise RewritePublicationRefused(
            f"{register_record_p} names no records it registered (`inputs` is {inputs!r}), so the "
            "rewritten release's lineage could not be kept"
        )
    published, candidate, identity = _refuse_unpublishable(b, staged, evidence, root, register_record_p)
    validate_step = _validate_step(b, phase, root)
    try:
        runtime.verify_runtime_for_releases(
            [(root, store_id, validate_step.name)], registry_root=b.root.parent, lock=lock
        )
    except runtime.RuntimeGuardError as exc:
        raise RewritePublicationRefused(f"the runtime that would validate it is refused: {exc}") from exc
    return _Publication(
        bundle=b,
        root=root,
        staged=staged,
        evidence=evidence,
        identity=identity,
        published=published,
        candidate=candidate,
        phase=phase,
        replaced_register=replaced_register,
        validate_step=validate_step,
        stamp=register.unused_archive_stamp(store_id, root),
    )


def publish_rewrite(
    store_id: str,
    staged: Path | str,
    evidence_prefix: Path | str,
    *,
    registry_root: Path | str | None = None,
    artifact_root: Path | str | None = None,
    lock: Path | None = None,
) -> dict[str, Any] | None:
    """Publish the rewritten release staged at `staged` over `store_id`'s published Store.

    Returns the Validation Record written, or None when this staged release
    is already the published one. Raises `RewritePublicationRefused`, having
    left the published Store, `records/` and `validation.yaml` as they were
    and the staged release where it was. The caller holds the release lock.
    `lock` is the `pixi.lock` the validating runtime must match (the
    repository's by default).
    """
    paths.require_valid_store_id(store_id)
    root = Path(artifact_root) if artifact_root is not None else paths.artifact_root()
    staged = Path(staged)
    b = bundle.load(store_id, registry_root=registry_root)

    _finish_own_publication(store_id, root)
    if _already_published(store_id, staged, root):
        return None
    p = _prepare(b, staged, evidence_prefix, root, lock)

    partial = paths.partial_store_path(store_id, root=root)
    validate_p = paths.record_path(store_id, p.validate_step.name, root=root)
    published: dict[str, Any] = {}

    def stage() -> None:
        staged.rename(partial)
        run.fsync_dir(partial.parent)

    def unstage() -> None:
        if os.path.lexists(partial) and not os.path.lexists(staged):
            partial.rename(staged)
            run.fsync_dir(staged.parent)

    def work(snapshot: Path) -> Mapping[str, Any]:
        run.write_record_atomically(
            _rewrite_record(store_id, root, p.evidence, p.identity, staged),
            paths.record_path(store_id, REWRITE_STEP, root=root),
        )
        run.execute_step(p.validate_step, store_id, artifact_root=root, check=False)
        validate_record = run.load_record(store_id, p.validate_step.name, root=root)
        replaced = p.bundle.validation.get("warnings") if isinstance(p.bundle.validation, Mapping) else None
        status, warnings, deviations, carried, legacy = _judge_validation(
            validate_record,
            convert_legacy=p.evidence.convert_legacy,
            replaced_warnings=replaced,
        )
        validation, marker = _assemble(
            p, validate_record or {}, status, warnings, deviations, carried, legacy, snapshot
        )
        published["validation"] = validation
        return marker

    def refuse(exc: register.RegisterError, notes: str) -> RewritePublicationRefused:
        return RewritePublicationRefused(
            f"Refused to publish {staged} over {store_id}: {exc}\nNothing was published: the "
            "published Store, records/ and validation.yaml are as they were, and the staged "
            f"release is back at its path.{notes}"
        )

    # The replaced release's verdict is in the snapshot: any validate record
    # from here on is this call's, and a refusal keeps only that one.
    staged_publication.publish(staged_publication.Staging(
        store_id=store_id,
        root=root,
        stamp=p.stamp,
        stage=stage,
        unstage=unstage,
        work=work,
        refuse=refuse,
        evidence=lambda: [staged_publication.Evidence(
            validate_p,
            paths.work_dir(store_id, root=root) / f"publish-rewrite-refused-{p.stamp}-validate.json",
            "validate record",
        )],
        clear=(validate_p,),
        boundaries=("rewrite-snapshot-taken", "rewrite-staged"),
    ))
    return published["validation"]


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="publish-rewrite",
        description="Publish a Store Release `opengwasdb rewrite-release` staged beside the published one (#533).",
    )
    parser.add_argument("store_id", help="the registered Store Release, e.g. OGS-00015")
    parser.add_argument("--staged", required=True, type=Path, help="the rewritten release, beside the published Store")
    parser.add_argument(
        "--evidence", required=True, type=Path,
        help="prefix of the rewrite's evidence: <prefix>.cmd, .log, .time, .start, .end, .exit",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from ogstores import release

    args = parse_args(argv)
    root = paths.artifact_root()
    locks = release.ReleaseLocks(root)
    try:
        locks.acquire(args.store_id)
    except release.ReleaseInProgressError as exc:
        print(f"publish-rewrite: {exc}", file=sys.stderr)
        return 1
    try:
        record = publish_rewrite(args.store_id, args.staged, args.evidence, artifact_root=root)
    except register.RegisterError as exc:
        print(f"publish-rewrite: {exc}", file=sys.stderr)
        return 1
    finally:
        locks.release_all()
    if record is None:
        print(f"publish-rewrite: {args.staged} is already {args.store_id}'s published Store; nothing to do")
        return 0
    rewrite = record["rewrite"]
    print(
        f"publish-rewrite: published {rewrite['release_id']} (format {rewrite['format_version']}) as "
        f"{args.store_id}, replacing {rewrite['source_release_id']} (format "
        f"{rewrite['source_format_version']}), archived at {record['replaced']['archive']}; "
        f"validation {record['status']}, deviations {rewrite['deviations'] or 'none'}, "
        f"carried warnings {len(rewrite['carried_warnings']) or 'none'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
