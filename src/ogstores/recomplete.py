"""Complete a published release again from its own observed associations (ADR 0037, amendment for stores#665).

A completed Store holds every observed association its Observed-Only source held,
so completing it against another LD panel, or with other options, needs no
rebuild from the study files.

    pixi run recomplete OGS-00014             run it, or resume an interrupted run
    pixi run recomplete OGS-00014 --dry-run   show the steps; write nothing
    pixi run recomplete OGS-00014 --start-afresh   discard an earlier attempt first
    pixi run recomplete OGS-00032 --from-source    build it again from its study files first
    pixi run recomplete OGS-00032 --from-source --hold   stop before publishing, for a check

`--from-source` is for a change the observed associations need too, a source
reader's repair say (opengwas/opengwasdb#367). The recipe's planned build phase
then runs in the private root in place of the extraction, so the live completed
Store serves throughout, where a forced release publishes the Observed-Only
Store first. `--hold` stops once the new Store is finished and checked, and
prints where it is; the same command without it publishes that Store.

The recipe's `complete` and `post` blocks say what the new completion is, and it
must declare a `release_revision` no release has served. One call, under the
release's run lock:

1. refuses, before writing anything, a release this route cannot stand for
   (`_prepare`): one whose recipe no longer describes the observed data it
   holds, one changed since its completion by an Increment, a correction or a
   rewrite, or one whose new `release_id` has been served;
2. works under a private Artifact Root inside the release's `work/`
   (`paths.recompletion_root`), so the live Store serves throughout. There
   `opengwasdb extract-observed` writes the live Store's observed associations
   as the Observed-Only release a build would have published, `check-observed-view`
   proves one is the other's, and the recipe's planned completion phase runs on
   it exactly as `plan` gives it for that root, its Observed-View Check last;
3. registers it as `register` does a completion phase (records against plan,
   identity, producer evidence), then publishes through
   `staged_publication.publish`. The replaced Store is archived with its
   records, never deleted.

A failed or stopped run leaves the private root, and the same command continues
from its last finished step, or from the checkpoint of a Hybrid build or of the
completion. It continues only the same work: the plan, the engine and the live
release are recorded when it starts (`STATE`), and another of any is refused.
What an attempt saved is deleted only by `--start-afresh`.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import struct
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ogstores import (
    amendment,
    bundle,
    engine,
    increment,
    manifest,
    paths,
    register,
    release_identity,
    resources,
    run,
    runtime,
    staged_publication,
)
from ogstores.plan import (
    BUILD_PHASE,
    COMPLETION_PHASE,
    OBSERVED_VIEW_CHECK_COMMAND,
    OBSERVED_VIEW_CHECK_N_RANDOM,
    OBSERVED_VIEW_CHECK_SEED,
    OBSERVED_VIEW_CHECK_STEP,
    OBSERVED_VIEW_VERDICT_FILENAME,
    REGISTER_STEPS,
    Step,
    declared_worker_count,
    plan,
)
from ogstores.store_info import store_info

BLOCK: str = amendment.RECOMPLETION_BLOCK
#: The layouts `opengwasdb extract-observed` reads (opengwasdb ADR 0126).
LAYOUTS: frozenset[str] = frozenset({"dense", "hybrid"})
#: What the attempt under the private root was started from.
STATE: str = "recompletion.json"
#: Changes to a completed release that its build and completion records do not describe. Completing
#: one again would have to carry their history forward, which no ruling yet covers.
UNSUPPORTED_BLOCKS: tuple[str, ...] = ("increments", "correction", "rewrite")
#: Those a build from source holds already: its rows are the bundle's, with every published Increment
#: folded in and every effect-scale correction applied (`amendment.unapplied_corrections` proves that).
REBUILT_BLOCKS: tuple[str, ...] = ("increments", "correction")
#: An effect-scale correction the recipe's rows apply for the first time, as the entry of
#: `effect_scale_corrections` its publication adds, with `release_id` blank until then.
BUILT_IN_CORRECTION: str = "corrections/built-in.json"
#: Where `build-hybrid` keeps the release it was writing, inside its checkpoint (opengwasdb #227).
ENGINE_STAGED: str = "staged"
#: Its markers, there too, of the phases that leave files it does not check when it resumes.
UNCHECKED_PHASES: tuple[str, ...] = ("fold.done", "dense_bands.done")
#: How soon a crash after such a marker leaves those files in doubt: far beyond the kernel's own write-back.
UNWRITTEN_SECONDS: int = 600
PROC_STAT: Path = Path("/proc/stat")
#: The host's login records (utmp(5)): each one's type, user and time, and the two types read here.
WTMP: Path = Path("/var/log/wtmp")
WTMP_RECORD: struct.Struct = struct.Struct("<h42x8s288xi40x")
RUN_LEVEL, BOOTED = 1, 2
#: The completed Store as an in-place step received it, kept beside it until the step succeeds.
RECEIVED_PREFIX: str = ".received-by-"
COPYING_SUFFIX: str = ".copying"
BOUNDARIES: tuple[str, str] = ("recompletion-snapshot-taken", "recompletion-staged")


class RecompletionRefused(register.RegisterError):
    """The release is not completed again; the published release is as it was."""


@dataclass(frozen=True)
class _Work:
    """One release's re-completion, checked before anything is written."""

    bundle: bundle.Bundle
    root: Path
    #: The live release, as `opengwasdb info` reports it.
    live: Mapping[str, Any]
    build_release_id: str
    #: What makes the observed data (`extract-observed` and its check, or the planned build phase),
    #: then the planned completion phase, all under `private`.
    steps: list[Step]
    engine: engine.EngineIdentity
    n_completion: int
    #: The observed data is built again from the study files, not extracted from the live Store.
    from_source: bool = False
    #: The new record's `effect_scale_corrections`: the replaced one's, and one built in now.
    correction_history: tuple[Mapping[str, Any], ...] = ()

    @property
    def store_id(self) -> str:
        return self.bundle.store_id

    @property
    def private(self) -> Path:
        return paths.recompletion_root(self.store_id, root=self.root)

    @property
    def observing(self) -> list[Step]:
        """The steps that make the Observed-Only Store the completion starts from."""
        return [step for step in self.steps if step not in self.completion]

    @property
    def completion(self) -> list[Step]:
        return self.steps[-self.n_completion:]

    @property
    def observed_release_id(self) -> str:
        return release_identity.phase_release_id(self.bundle, BUILD_PHASE)

    def state(self) -> dict[str, Any]:
        return {
            "source_release_id": self.live["release_id"],
            "source_fingerprint": self.live["fingerprint"],
            "opengwasdb_rev": self.engine.commit,
            "steps": [[step.name, list(step.argv)] for step in self.steps],
            **({bundle.EFFECT_SCALE_HISTORY: list(self.correction_history)} if self.correction_history else {}),
            **({"release_id": release_identity.phase_release_id(self.bundle, COMPLETION_PHASE)}
               if self.from_source else {}),
        }

    def record(self, name: str) -> dict[str, Any] | None:
        return run.read_record(paths.record_path(self.store_id, name, root=self.private))

    def done(self, step: Step) -> bool:
        return release_identity.record_succeeded(self.record(step.name)) is True


def _extraction_steps(b: bundle.Bundle, live: Path, private: Path) -> list[Step]:
    """`extract-observed` from the live Store into the private root, and the check that proves it.

    Both name the private Store by its canonical path, so `run.execute_step` runs them on its
    staged one: it takes its place only once checked, as a build's does once validated.
    """
    store_p = paths.store_path(b.store_id, root=private)
    pins = bundle.declared_reference_pins(b, "complete")
    argv = ["opengwasdb", "extract-observed", str(live), str(store_p),
            "--release-id", release_identity.phase_release_id(b, BUILD_PHASE)]
    for flag in bundle.CPRA_REFERENCE_FLAGS:
        argv.extend([f"--{flag}", str(pins[flag])])
    workers = declared_worker_count(b, "complete", "build")
    if workers is not None:
        argv.extend(["--n-workers", str(workers)])
    return [
        Step(name=run.EXTRACT_OBSERVED_STEP, argv=argv, phase=COMPLETION_PHASE,
             inputs=[live, *(Path(pins[flag]) for flag in bundle.CPRA_REFERENCE_FLAGS)], outputs=[store_p]),
        Step(name=run.EXTRACTION_CHECK_STEP, phase=COMPLETION_PHASE, inputs=[store_p, live], outputs=[],
             argv=["opengwasdb", OBSERVED_VIEW_CHECK_COMMAND, str(store_p), str(live),
                   "--seed", str(OBSERVED_VIEW_CHECK_SEED), "--n-random", str(OBSERVED_VIEW_CHECK_N_RANDOM),
                   "--output", str(paths.work_dir(b.store_id, root=private) / "extraction-check.json")]),
    ]


def _refuse_unsupported(b: bundle.Bundle, root: Path, *, from_source: bool) -> Mapping[str, Any]:
    """The completion register record of a release this route can complete again, or a refusal."""
    store_id = b.store_id
    if not b.completes_own_store or b.layout not in LAYOUTS:
        raise RecompletionRefused(
            f"{store_id} is not a {' or '.join(sorted(LAYOUTS))} release that completes its own Store (ADR 0037); "
            "a Ragged release is rebuilt from source")
    record_p = paths.record_path(store_id, REGISTER_STEPS[COMPLETION_PHASE], root=root)
    try:
        registered = run.read_record(record_p)
    except ValueError as exc:
        raise RecompletionRefused(str(exc)) from exc
    if release_identity.record_succeeded(registered) is not True or registered is None:
        raise RecompletionRefused(
            f"{store_id} has published no completion ({record_p}), so there is none to do again: "
            f"`pixi run release {store_id}` completes it")
    changed = [key for key in UNSUPPORTED_BLOCKS
               if registered.get(key) and not (from_source and key in REBUILT_BLOCKS)]
    if changed:
        raise RecompletionRefused(
            f"{store_id} was changed after its completion ({', '.join(changed)} in {record_p}). Completing it again "
            "would drop that history from its records, so this route does not")
    return registered


def _live(b: bundle.Bundle, root: Path) -> Mapping[str, Any]:
    """`opengwasdb info` of the live Store, held to the release the registry published."""
    store_p = paths.store_path(b.store_id, root=root)
    try:
        info = store_info(store_p, fingerprint=True)
    except (OSError, ValueError) as exc:
        raise RecompletionRefused(f"`opengwasdb info` cannot read the live Store {store_p}: {exc}") from exc
    expected = {
        "store_id": b.store_id,
        "release_id": bundle.registered_release_id(b),
        "completion_state": "reference_completed",
        "format_version": runtime.REQUIRED_FORMAT_VERSION,
    }
    differs = [f"{key} {info.get(key)!r}, not {value!r}" for key, value in expected.items() if info.get(key) != value]
    if release_identity.identity_of(info) is None:
        differs.append("no fingerprint")
    if differs:
        raise RecompletionRefused(f"the live Store {store_p} reports {'; '.join(differs)}")
    return info


def _kept_observed_data(b: bundle.Bundle, root: Path) -> str:
    """The `--release-id` the live release's observed data was built under, once the recipe is held to that data."""
    store_id = b.store_id
    try:
        changes = amendment.observed_data_changes(b, root, release_identity.phase_release_id(b, BUILD_PHASE))
        built_as = amendment.recorded_build_release_id(b, root)
    except ValueError as exc:
        raise RecompletionRefused(str(exc)) from exc
    if changes or built_as is None:
        listed = "\n".join(f"  {change}" for change in changes) or "  its build record names no one --release-id"
        raise RecompletionRefused(
            f"{store_id}'s recipe no longer describes the observed data its release holds, which this route keeps:\n"
            f"{listed}\nA change to the observed data is a rebuild (`pixi run recomplete {store_id} --from-source`, or "
            f"`pixi run release {store_id} --config force=1`)")
    return built_as


def _refuse_unstaged_inputs(b: bundle.Bundle) -> None:
    """Refuse a build whose recipe needs a file this route does not stage: a carried Column Map or recorded regions."""
    column_map = bundle.column_map_binding(b.build)
    if (column_map is not None and column_map.file is not None) or b.sparse_regions_path is not None:
        raise RecompletionRefused(
            f"{b.store_id}'s build reads a carried Column Map or recorded regions, which this route does not stage: "
            f"rebuild it with `pixi run release {b.store_id} --config force=1`")


def _prepare(b: bundle.Bundle, root: Path, registry_root: Path, lock: Path | None, from_source: bool) -> _Work:
    """Every check made before anything is written (module docstring, step 1)."""
    store_id = b.store_id
    if paths.serving_paths_configured():
        raise RecompletionRefused("this route works beside the serving Store, not in a staged deployment")
    bundle.refuse_unbuildable([b])
    private = paths.recompletion_root(store_id, root=root)
    staged_publication.refuse_leftovers(
        store_id, root, RecompletionRefused, action="completing it again",
        # Where a run killed as it published had taken the completed Store from.
        staged=paths.partial_store_path(store_id, root=private) if private.exists() else None)
    _refuse_unsupported(b, root, from_source=from_source)
    observed_id = release_identity.phase_release_id(b, BUILD_PHASE)
    if from_source:
        _refuse_unstaged_inputs(b)
        if release_identity.revision(b) is None:
            raise RecompletionRefused(
                f"{store_id}'s build.yaml declares no `{release_identity.REVISION_KEY}`: a rebuild of a served release "
                "takes the next one, and only its operator then finishes an interrupted publication")
    built_as = observed_id if from_source else _kept_observed_data(b, root)
    live = _live(b, root)
    history = _correction_history(b, live, from_source=from_source)
    planned = release_identity.bind_evidence(plan(b, artifact_root=private))
    completion = [step for step in planned if step.phase == COMPLETION_PHASE]
    ran = engine.identify()
    try:
        release_identity.require_unclaimed(b, root, release_identity.phase_release_id(b, COMPLETION_PHASE), live=live)
        if from_source:
            release_identity.require_unclaimed(b, root, observed_id, live=live)
            runtime.verify_runtime_for_releases([(root, store_id, "build")], registry_root=registry_root, lock=lock)
        else:
            runtime.verify_runtime_for_commands([run.EXTRACT_OBSERVED_STEP], lock=lock)
        for step in completion:
            # Asked now: a gated completion would otherwise be refused only once the extraction had run.
            if step.name == "complete" and step.evidence_rule is not None:
                release_identity.require_reviewed_producer(
                    step.evidence_rule, ran.commit, use=f"complete {store_id} again with {step.argv[1]}")
        runtime.verify_runtime_for_releases(
            [(root, store_id, "completion-validate")], registry_root=registry_root, lock=lock)
        resources.verify_indexed_subsets_for_releases([(str(root), store_id)], registry_root=registry_root)
        if bundle.declares_not_imputed(b):
            resources.verify_not_imputed(b)
    except (release_identity.ReleaseIdentityError, runtime.RuntimeGuardError, resources.IndexedSubsetRuntimeError,
            resources.ReferenceResourceError) as exc:
        raise RecompletionRefused(str(exc)) from exc
    observing = ([step for step in planned if step.phase == BUILD_PHASE] if from_source
                 else _extraction_steps(b, paths.store_path(store_id, root=root), private))
    return _Work(
        bundle=b, root=root, live=live, build_release_id=built_as, engine=ran, from_source=from_source,
        steps=[*observing, *completion], n_completion=len(completion), correction_history=history,
    )


def _progress(w: _Work, step: Step) -> str:
    """What a dry run says an open attempt already holds of `step`."""
    if w.done(step):
        return " (done)"
    if w.from_source and step in w.observing and run.is_store_producing_step(step) and w.private.exists():
        saved = _saved_build(w)
        return f" (continues from {saved})" if saved is not None else ""
    return ""


def _open_attempt(w: _Work, *, start_afresh: bool) -> None:
    """Record what this attempt starts from, or hold an earlier one to it."""
    if start_afresh and w.private.exists():
        shutil.rmtree(w.private)
    if _has_attempt(w.private):
        _refuse_another_attempt(w)
        return
    w.private.mkdir(parents=True, exist_ok=True)
    run.write_record_atomically(w.state(), w.private / STATE)


def _has_attempt(private: Path) -> bool:
    """Whether an attempt is open; a run stopped as it made the private root leaves it empty."""
    return private.exists() and any(private.iterdir())


def _refuse_another_attempt(w: _Work) -> None:
    """Refuse an open attempt that is not of this plan, engine and source release."""
    started = run.read_record(w.private / STATE)
    if started != w.state():
        differs = [key for key, value in w.state().items() if (started or {}).get(key) != value]
        raise RecompletionRefused(
            f"{w.private} holds an attempt started from another {', '.join(differs)}. "
            "One attempt is one plan, engine and source release: `--start-afresh` discards it")
    _refuse_changed_rows(w)


def _remove_published_attempt(private: Path, release_id: str) -> None:
    """Remove the private root a publication of `release_id` left; an attempt at another release stays."""
    started = run.read_record(private / STATE) if _has_attempt(private) else None
    if started is not None and not any(release_id in argv for _name, argv in started["steps"]):
        print(f"recomplete: {private} holds an open attempt at another release, and is kept")
        return
    shutil.rmtree(private, ignore_errors=True)


def _refuse_changed_rows(w: _Work) -> None:
    """Refuse an attempt whose build read other rows than the bundle gives now: no argument names them."""
    built = paths.build_manifest_path(w.store_id, root=w.private)
    if w.from_source and built.exists() and not manifest.build_manifest_is_current(
            w.bundle.analyses_path, built, paths.build_manifest_sidecar_path(w.store_id, root=w.private)):
        raise RecompletionRefused(
            f"{w.private} was built from other rows than {w.bundle.analyses_path} now gives: "
            "`--start-afresh` discards it")


def _saved_build(w: _Work) -> Path | None:
    """The checkpoint an unfinished build of this attempt left, or None where it saved nothing. Writes nothing.

    Only `build-hybrid --checkpoint` keeps one. A finished Store no successful record names is refused: the
    engine had written it, and nothing here deletes that unasked.
    """
    partial = paths.partial_store_path(w.store_id, root=w.private)
    if os.path.lexists(partial):
        raise RecompletionRefused(
            f"{partial} is a Store its build finished, and no successful record of that build exists: the run was "
            "stopped before writing it. Nothing was run or deleted; `--start-afresh` discards it and builds again")
    checkpoint = paths.checkpoint_beside(partial)
    if not checkpoint.is_dir():
        return None
    _refuse_changed_study_files(w, checkpoint)
    _refuse_unwritten_phases(checkpoint)
    return checkpoint


def _refuse_changed_study_files(w: _Work, checkpoint: Path) -> None:
    """Refuse a checkpoint whose study files changed since its build began, which wrote its manifest first.

    The engine holds a checkpoint to its build manifest and references, never to the files the manifest
    names, which a resumed build may not read again. The change time shows a file replaced by an older one too.
    """
    built = paths.build_manifest_path(w.store_id, root=w.private)
    began = built.stat().st_mtime_ns
    with open(built, encoding="utf-8", newline="") as handle:
        files = sorted({Path(row["source_file"]) for row in csv.DictReader(handle, delimiter="\t")})
    changed = [str(path) for path in files if not path.exists() or path.stat().st_ctime_ns > began]
    if changed:
        raise RecompletionRefused(
            f"{len(changed)} of the {len(files)} study files have changed since the build that left {checkpoint} "
            f"began, {changed[0]} the first. Nothing was run or deleted; `--start-afresh` builds from them as they are")


def _crashes() -> list[float]:
    """When this host started after going down with no orderly shutdown, oldest first.

    From the login records `last -x` reads, and the kernel's own start time where they lack it.
    """
    down, crashes, starts = False, [], []
    for path in sorted(WTMP.parent.glob(f"{WTMP.name}*"), key=lambda path: path.stat().st_mtime):
        content = path.read_bytes()
        for kind, user, when in WTMP_RECORD.iter_unpack(content[:len(content) // WTMP_RECORD.size * WTMP_RECORD.size]):
            if kind == RUN_LEVEL and user == b"shutdown":
                down = True
            elif kind == BOOTED:
                starts.append(when)
                if not down:
                    crashes.append(float(when))
                down = False
    last = next(int(line.split()[1]) for line in PROC_STAT.read_text().splitlines() if line.startswith("btime "))
    return crashes if any(abs(last - when) < UNWRITTEN_SECONDS for when in starts) else [*crashes, float(last)]


def _refuse_unwritten_phases(checkpoint: Path) -> None:
    """Refuse a phase whose files a crashed host may not have written to its disk.

    The engine reads back the files of `UNCHECKED_PHASES` as they are: a lost band chunk would read as no
    association, a lost name as no rsid. An orderly shutdown writes everything first; a crash can lose
    what was written moments before.
    """
    for marker in (checkpoint / name for name in UNCHECKED_PHASES):
        if marker.exists() and any(0 <= start - marker.stat().st_mtime < UNWRITTEN_SECONDS for start in _crashes()):
            raise RecompletionRefused(
                f"the host crashed and restarted within {UNWRITTEN_SECONDS // 60} minutes of {marker} being written, "
                "so what it records may not have reached the disk. Nothing was run or deleted; `--start-afresh` "
                "builds again")


def _keep_staged_release(checkpoint: Path, partial: Path) -> None:
    """Put the release a killed build was writing where its engine looks for it on a resume.

    A build that fails moves it into its checkpoint itself. One stopped outright (SIGKILL, a lost or
    rebooted host) leaves it beside the destination, and the engine then refuses the checkpoint. The
    rename is the one the engine would have made; the engine still holds every saved file to the
    checkpoint's record of it. Only that build wrote here, and it is dead: its supervisor ends it with
    the run, and the caller holds the release's run lock.
    """
    kept = checkpoint / ENGINE_STAGED
    # An adopted release leaves this beside it, empty, if the run stops in between.
    left = [path for path in sorted(partial.parent.glob(f".{partial.name}.tmp.*")) if any(path.iterdir())]
    if kept.is_dir() and not left:
        return
    if kept.exists() or len(left) != 1:
        raise RecompletionRefused(
            f"the stopped build's checkpoint {checkpoint} needs the one release it was writing, and there "
            f"{'is' if kept.exists() else 'is none'} in it and {len(left)} beside it "
            f"({', '.join(path.name for path in left) or 'none'}). Nothing was run or deleted; "
            "`--start-afresh` discards it all and builds again")
    left[0].rename(kept)
    run.fsync_dir(kept.parent)
    run.fsync_dir(partial.parent)


def _build(w: _Work) -> None:
    """The recipe's build phase, validated and put in place as the private root's published Store.

    A stopped build continues from its checkpoint (`_saved_build`), and one that saved none
    starts again whole; a later step of the phase does not repeat it.
    """
    store_p = paths.store_path(w.store_id, root=w.private)
    if store_p.is_dir():
        return
    (build,) = [step for step in w.observing if run.is_store_producing_step(step)]
    saved = None if w.done(build) else _saved_build(w)
    if saved is not None:
        _keep_staged_release(saved, paths.partial_store_path(w.store_id, root=w.private))
        # Its build manifest stays as it is: the checkpoint records that file's identity.
        print(f"recomplete: continuing {w.store_id}'s stopped build from {saved}", flush=True)
    elif not w.done(build):
        # Nothing here holds finished work, so what a stopped build left is removed whole.
        shutil.rmtree(paths.store_dir(w.store_id, root=w.private), ignore_errors=True)
        paths.work_dir(w.store_id, root=w.private).mkdir(parents=True)
        manifest.materialise_build_manifest(
            w.bundle.analyses_path, paths.build_manifest_path(w.store_id, root=w.private),
            paths.build_manifest_sidecar_path(w.store_id, root=w.private))
    for step in w.observing:
        if w.done(step):
            continue
        continues = step is build and saved is not None
        try:
            run.execute_step(step, w.store_id, artifact_root=w.private, continue_build=continues)
        except run.StepExecutionError as exc:
            if not continues:
                raise
            raise run.StepExecutionError(
                f"{exc}\nThe build did not finish from its checkpoint {saved}. What that holds is kept, and the same "
                "command tries it again; `--start-afresh` discards it", exc.result) from exc
    # A build's errors would otherwise wait for the completed Store's own validation to be seen.
    register.validate_verdict(w.record(register.phase_validate_step(w.observing)))
    paths.partial_store_path(w.store_id, root=w.private).rename(store_p)
    run.fsync_dir(store_p.parent)


def _extract(w: _Work) -> None:
    """The live Store's observed view, proved and put in place as the private root's published Store."""
    store_p = paths.store_path(w.store_id, root=w.private)
    if store_p.is_dir():
        return
    partial = paths.partial_store_path(w.store_id, root=w.private)
    extract, check = w.observing
    if not w.done(extract):
        # Nothing but this step has written here, so what a stopped one left is removed whole.
        shutil.rmtree(paths.store_dir(w.store_id, root=w.private), ignore_errors=True)
        paths.work_dir(w.store_id, root=w.private).mkdir(parents=True)
        run.execute_step(extract, w.store_id, artifact_root=w.private)
    run.execute_step(check, w.store_id, artifact_root=w.private)
    register.require_passing_observed_view_check(
        w.store_id, w.record(check.name), paths.record_path(w.store_id, check.name, root=w.private))
    partial.rename(store_p)
    run.fsync_dir(store_p.parent)


def _complete(w: _Work, registry_root: Path, lock: Path | None) -> None:
    """The recipe's completion phase on the extracted Store, from its first unfinished step."""
    checkpoint = paths.completion_checkpoint_path(w.store_id, root=w.private)
    remaining = list(w.completion)
    while remaining and w.done(remaining[0]):
        remaining.pop(0)
    if not remaining:
        return
    try:
        # Now that its Observed-Only parent exists, the whole phase is asked for, as `release` asks.
        runtime.verify_runtime_for_releases(
            [(w.private, w.store_id, step.name) for step in remaining], registry_root=registry_root, lock=lock)
    except runtime.RuntimeGuardError as exc:
        raise RecompletionRefused(str(exc)) from exc
    _restore_received(w)
    for step in remaining:
        resources.stage_not_imputed_for_step(w.bundle, w.private, step.inputs)
        with _received(w, step):
            run.execute_step(
                step, w.store_id, artifact_root=w.private,
                # A staged Store with no checkpoint is an unrecorded one: a gated completion judges it
                # (`run._retry_after_engine_exit`), and any other is made again.
                resume=step.name == "complete" and (checkpoint.exists() or step.evidence_rule is not None),
            )


def _received_path(w: _Work, step: Step) -> Path:
    return paths.store_dir(w.store_id, root=w.private) / f"{RECEIVED_PREFIX}{step.name}"


@contextmanager
def _received(w: _Work, step: Step) -> Iterator[None]:
    """Keep the completed Store as a step that writes it in place received it, until that step succeeds.

    A step stopped part-way leaves bytes no record describes, and a Dense completion has no
    evidence that would refuse them. The copy shares its blocks where the filesystem can.
    """
    if step.name in ("complete", OBSERVED_VIEW_CHECK_STEP, register.phase_validate_step(w.completion)):
        yield
        return
    staged, kept = paths.partial_store_path(w.store_id, root=w.private), _received_path(w, step)
    copying = kept.with_name(f"{kept.name}{COPYING_SUFFIX}")
    try:
        subprocess.run(["cp", "-a", "--reflink=auto", str(staged), str(copying)],
                       check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RecompletionRefused(f"{staged} could not be copied before {step.name}: {exc.stderr.strip()}") from exc
    copying.rename(kept)
    yield
    shutil.rmtree(kept)


def _restore_received(w: _Work) -> None:
    """Put the Store back as an unfinished in-place step received it, and drop every other copy."""
    staged = paths.partial_store_path(w.store_id, root=w.private)
    unfinished = {_received_path(w, step) for step in w.completion if not w.done(step)}
    for kept in sorted(paths.store_dir(w.store_id, root=w.private).glob(f"{RECEIVED_PREFIX}*")):
        if kept in unfinished:
            shutil.rmtree(staged, ignore_errors=True)
            kept.rename(staged)
        else:
            shutil.rmtree(kept)


def _records(w: _Work) -> dict[str, dict[str, Any]]:
    """Each step's successful record, held to its plan as `register_release` holds them."""
    records: dict[str, dict[str, Any]] = {}
    for step in w.steps:
        record = w.record(step.name)
        if record is None or release_identity.record_succeeded(record) is not True:
            raise RecompletionRefused(f"step {step.name!r} has no successful record under {w.private}")
        register.check_argv_drift(step, record, w.store_id, artifact_root=w.private)
        records[step.name] = record
    register.require_passing_observed_view_check(
        w.store_id, records.get(OBSERVED_VIEW_CHECK_STEP),
        paths.record_path(w.store_id, OBSERVED_VIEW_CHECK_STEP, root=w.private))
    return records


def _earlier_records(w: _Work) -> dict[str, dict[str, Any]]:
    """The published build phase's records: the build whose observed data the new release holds."""
    registered = run.read_record(paths.record_path(w.store_id, REGISTER_STEPS[BUILD_PHASE], root=w.root)) or {}
    names = [Path(str(item)).stem for item in registered.get("inputs") or []]
    found = {name: run.read_record(paths.record_path(w.store_id, name, root=w.root)) for name in names}
    return {name: record for name, record in found.items() if record is not None}


def _rebuilt_releases(w: _Work, release_id: str) -> dict[str, dict[str, int]]:
    """The replaced record's `REBUILT_RELEASES`, with this release where it is built from source."""
    earlier = ((w.bundle.validation or {}).get(BLOCK) or {}).get(amendment.REBUILT_RELEASES) or {}
    published = [inc for inc in increment.load(w.bundle) if inc.status == "published"]
    found = {**earlier, **({release_id: len(published)} if w.from_source and published else {})}
    return {amendment.REBUILT_RELEASES: found} if found else {}


def _assemble(
    w: _Work, records: Mapping[str, dict[str, Any]], identity: Mapping[str, Any], stamp: str, snapshot: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The new Validation Record and `publication.json`, from `register`'s builders."""
    completion = {step.name: records[step.name] for step in w.completion}
    status, warnings, _errors = register.validate_verdict(completion.get(register.phase_validate_step(w.completion)))
    observing = {step.name: records[step.name] for step in w.observing}
    observed = register.harvest_observed_measurements(
        w.completion, completion, w.bundle,
        is_resumed=records["complete"]["argv"][1] in release_identity.RESUMED_COMPLETIONS.values(),
        manifest_path=paths.build_manifest_path(w.store_id, root=w.private if w.from_source else w.root),
        earlier_records=observing if w.from_source else {**_earlier_records(w), **observing},
        store_dir=paths.partial_store_path(w.store_id, root=w.root),
    )
    observed["release_id"] = identity["release_id"]
    validation, marker = staged_publication.republication(
        b=w.bundle, root=w.root, phase=COMPLETION_PHASE, stamp=stamp, snapshot=snapshot, now=run.utc_timestamp(),
        status=status, warnings=warnings,
        validator=register.recorded_engine(completion[register.phase_validate_step(w.completion)]),
        wrote_store=register.phase_engine(w.completion, completion),
        engines=register.engines_of(records.items()), observed=observed,
        # A build phase has its own register record (`_register_build`).
        inputs=[str(paths.record_path(w.store_id, step.name, root=w.root))
                for step in (w.completion if w.from_source else w.steps)],
        blocks={BLOCK: {
            "source_release_id": w.live["release_id"],
            "observed_release_id": w.observed_release_id,
            "build_release_id": w.build_release_id,
            **({amendment.REBUILT_FROM_SOURCE: True} if w.from_source else {}),
            **_rebuilt_releases(w, str(identity["release_id"])),
        }},
        carried_validation=(
            {bundle.EFFECT_SCALE_HISTORY: list(w.correction_history)} if w.correction_history else None),
    )
    marker["identity"] = dict(identity)
    return validation, marker


def _built_in_correction(b: bundle.Bundle, live: Mapping[str, Any]) -> dict[str, Any] | None:
    """The bundle's `BUILT_IN_CORRECTION`, held to its table and to the live release; None without one."""
    path = b.root / BUILT_IN_CORRECTION
    if not path.is_file():
        return None
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        table = b.root / entry["table"]["path"]
        ids = [item["analysis_id"] for item in entry["rescaled"] if item["basis"] and item["to"]]
        wrong = [text for text, bad in (
            ("rescales nothing, or one Analysis twice", not ids or len(set(ids)) != len(ids)),
            (f"its table {table} is not the file it records", resources.sha256_file(table) != entry["table"]["sha256"]),
            ("it names a release_id, which its publication gives it", bool(entry["release_id"])),
            ("it has no erratum", not entry["erratum"]),
        ) if bad]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RecompletionRefused(f"{path} is not an effect-scale correction's entry: {exc!r}") from exc
    if wrong:
        raise RecompletionRefused(f"{path}: {'; '.join(wrong)}")
    recorded = (b.validation or {}).get(bundle.EFFECT_SCALE_HISTORY) or []
    if any({**e, "release_id": ""} == entry for e in recorded):
        return None  # an earlier publication added it
    if entry.get("replaced_release_id") != live["release_id"]:
        raise RecompletionRefused(
            f"{path} corrects release {entry.get('replaced_release_id')!r}, not the live {live['release_id']!r}")
    return entry


def _correction_history(
    b: bundle.Bundle, live: Mapping[str, Any], *, from_source: bool,
) -> tuple[Mapping[str, Any], ...]:
    """The `effect_scale_corrections` the new release carries, once the recipe's rows are held to apply each.

    A build from source starts from the files the corrections corrected, so a row without its
    correction would undo it (`amendment.unapplied_corrections`, which a forced release asks too).
    """
    history = list((b.validation or {}).get(bundle.EFFECT_SCALE_HISTORY) or [])
    built_in = _built_in_correction(b, live)
    if built_in is not None and not from_source:
        raise RecompletionRefused(f"{b.root / BUILT_IN_CORRECTION} changes stored effects: it needs --from-source")
    if built_in is not None:
        history.append({**built_in, "release_id": release_identity.phase_release_id(b, COMPLETION_PHASE)})
    if from_source:
        corrected = replace(b, validation={**(b.validation or {}), bundle.EFFECT_SCALE_HISTORY: history})
        if unapplied := amendment.unapplied_corrections(corrected):
            raise RecompletionRefused("the build would undo effect-scale corrections:\n  " + "\n  ".join(unapplied))
    return tuple(history)


def _register_build(w: _Work, records: Mapping[str, dict[str, Any]]) -> None:
    """The rebuilt build phase's register record, in place of the one the replaced release was built under."""
    path = paths.record_path(w.store_id, REGISTER_STEPS[BUILD_PHASE], root=w.root)
    observing = {step.name: records[step.name] for step in w.observing}
    run.write_record_atomically(register.build_register_record(
        step=REGISTER_STEPS[BUILD_PHASE], store_id=w.store_id, at=run.utc_timestamp(),
        inputs=[str(paths.record_path(w.store_id, name, root=w.root)) for name in observing], outputs=[],
        wrote_store=register.phase_engine(w.observing, observing), record_path=path,
        # Its Observed-Only Store was never published: the completed one holds what it held.
        published_store=None, replaced_archive=None), path)


def _registered_steps(w: _Work) -> set[str]:
    """The published build phase's records, which a rebuild replaces."""
    registered = run.read_record(paths.record_path(w.store_id, REGISTER_STEPS[BUILD_PHASE], root=w.root)) or {}
    return {Path(str(item)).name for item in registered.get("inputs") or []}


def _verified(w: _Work) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """The finished attempt's records and its Store's identity, held to the plan as `register` holds them."""
    records = _records(w)
    # Read under the private root, where the evidence's inputs are; a rename then changes no byte.
    return records, register.verify_publishable(
        w.bundle, COMPLETION_PHASE, w.completion, records, w.root, paths.partial_store_path(w.store_id, root=w.private))


def _publish(w: _Work) -> dict[str, Any]:
    """Put the finished Store and its records in place of the live release, archiving it."""
    from ogstores import release  # it imports the modules this one does, and `main` its locks

    route = release.Invocation(config={
        "registry_root": str(w.bundle.root.parent.absolute()), "artifact_root": str(w.root.absolute())})
    records, identity = _verified(w)
    staged = paths.partial_store_path(w.store_id, root=w.private)
    partial = paths.partial_store_path(w.store_id, root=w.root)
    stamp = register.unused_archive_stamp(w.store_id, w.root)
    published: dict[str, Any] = {}

    def stage() -> None:
        staged.rename(partial)
        run.fsync_dir(partial.parent)

    def unstage() -> None:
        if partial.exists() and not staged.exists():
            partial.rename(staged)
            run.fsync_dir(staged.parent)

    def work(snapshot: Path) -> Mapping[str, Any]:
        def write(steps: list[Step]) -> None:
            for step in steps:
                run.write_record_atomically(records[step.name], paths.record_path(w.store_id, step.name, root=w.root))

        # In the order the phases ran, which Snakemake reads from the records' times.
        write(w.observing)
        if w.from_source:
            _register_build(w, records)
        write(w.completion)
        published["validation"], marker = _assemble(w, records, identity, stamp, snapshot)
        return marker

    def refuse(exc: register.RegisterError, notes: str) -> RecompletionRefused:
        return RecompletionRefused(
            f"Refused to publish {w.store_id}'s new completion: {exc}\nThe published Store, records/ and "
            f"validation.yaml are as they were, and the completed Store is kept under {w.private}.{notes}")

    records_dir = paths.records_dir(w.store_id, root=w.root)
    replaced = {"complete.json", *(_registered_steps(w) if w.from_source else ())}
    staged_publication.publish(staged_publication.Staging(
        store_id=w.store_id, root=w.root, stamp=stamp, stage=stage, unstage=unstage, work=work, refuse=refuse,
        # The replaced records, which the archive keeps: a step no longer planned leaves none here.
        clear=tuple(p for p in (*(records_dir / name for name in sorted(replaced)),
                                *records_dir.glob("completion-*.json"))
                    if p.name != f"{REGISTER_STEPS[COMPLETION_PHASE]}.json"),
        boundaries=BOUNDARIES,
        finish=lambda: release.finish_publication(route, w.store_id, w.root, by=register.BY_OWN_RUN),
    ))
    return published["validation"]


def _already_published(b: bundle.Bundle, root: Path, from_source: bool) -> Mapping[str, Any] | None:
    """The register record of the recipe's completed release, when it is the one this route published last.

    By its ids and its completion's plan: a recipe changed since under the same
    `release_revision` is not published, and its id is refused as already served.
    """
    private, live = (str(paths.store_dir(b.store_id, root=r)) for r in (
        paths.recompletion_root(b.store_id, root=root), root))
    planned = [
        step for step in release_identity.bind_evidence(plan(b, artifact_root=root))
        if step.phase == COMPLETION_PHASE or from_source]
    recorded = {step.name: run.read_record(paths.record_path(b.store_id, step.name, root=root)) for step in planned}
    registered = run.read_record(paths.record_path(b.store_id, REGISTER_STEPS[COMPLETION_PHASE], root=root)) or {}
    block = registered.get(BLOCK)
    published = isinstance(block, Mapping) and (
        bool(block.get(amendment.REBUILT_FROM_SOURCE)) == from_source
        and bundle.registered_release_id(b) == release_identity.phase_release_id(b, COMPLETION_PHASE)
        and block.get("observed_release_id") == release_identity.phase_release_id(b, BUILD_PHASE)
        # Its steps ran on the private Store; one added since (`post_additions`) ran on the live one.
        and all([str(token).replace(private, live) for token in (recorded[step.name] or {}).get("planned_argv") or []]
                == list(step.argv) for step in planned)
    )
    return registered if published else None


def recomplete(
    store_id: str, *, registry_root: Path | str | None = None, artifact_root: Path | str | None = None,
    lock: Path | None = None, dry_run: bool = False, start_afresh: bool = False,
    from_source: bool = False, hold: bool = False,
) -> dict[str, Any] | None:
    """Complete `store_id`'s published release again and publish it; the caller holds its run lock.

    `from_source` builds its observed data again first, and `hold` stops before
    publishing. Returns the Validation Record written, or None for a dry run, a
    held attempt, or when the recipe's release is already published. Raises `RecompletionRefused`, or
    the failed step's error, with the published release as it was.
    """
    from ogstores import release  # as in `_publish`

    paths.require_valid_store_id(store_id)
    root = Path(artifact_root) if artifact_root is not None else paths.artifact_root()
    b = bundle.load(store_id, registry_root=registry_root)
    registry = b.root.parent
    private = paths.recompletion_root(store_id, root=root)
    if register.load_publication_marker(store_id, root) is not None:
        raise RecompletionRefused(
            f"{paths.publication_marker(store_id, root=root)} is a pending publication: "
            f"{register.awaiting_operator(store_id)}")
    published = _already_published(b, root, from_source)
    if published is not None:
        if not dry_run:
            if from_source:
                # Done already by whichever call finished the publication, unless it was not `release`'s.
                release.settle_rebuilt_files(
                    store_id, root, Path(str(published["replaced_archive"])), str(bundle.registered_release_id(b)))
                if not manifest.build_manifest_is_current(
                        b.analyses_path, paths.build_manifest_path(store_id, root=root),
                        paths.build_manifest_sidecar_path(store_id, root=root)):
                    raise RecompletionRefused(
                        f"{b.analyses_path} has changed since {bundle.registered_release_id(b)} was built from it: "
                        f"another rebuild declares the next `{release_identity.REVISION_KEY}`")
            _remove_published_attempt(private, str(bundle.registered_release_id(b)))
        print(f"recomplete: {store_id}'s published release is already the one its recipe plans; nothing to do")
        return None
    w = _prepare(b, root, registry, lock, from_source)
    if dry_run:
        if _has_attempt(w.private) and not start_afresh:
            _refuse_another_attempt(w)
        for step in w.steps:
            print(f"  {step.name}{'' if start_afresh else _progress(w, step)}: {' '.join(step.argv)}")
        print(f"  {REGISTER_STEPS[COMPLETION_PHASE]}: publish it in place of {w.live['release_id']}, archived under "
              f"{paths.replaced_dir(store_id, '<UTC>', root=root)}")
        return None
    _open_attempt(w, start_afresh=start_afresh)
    (_build if from_source else _extract)(w)
    _complete(w, registry, lock)
    verdict_p = paths.work_dir(store_id, root=w.private) / OBSERVED_VIEW_VERDICT_FILENAME
    if hold:
        _, identity = _verified(w)
        print(f"recomplete: {identity['release_id']} is finished and held at "
              f"{paths.partial_store_path(store_id, root=w.private)}; nothing is published. "
              "The same command without --hold publishes it")
        return None
    validation = _publish(w)
    if verdict_p.is_file():
        verdict_p.replace(paths.work_dir(store_id, root=root) / OBSERVED_VIEW_VERDICT_FILENAME)
    # The published Store holds everything the Observed-Only one did (its Observed-View Check).
    shutil.rmtree(private)
    return validation


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="recomplete", description="Complete a published release again from its own observed associations.")
    parser.add_argument("store_id", help="the registered Store, e.g. OGS-00014")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="check the release and show the steps; write nothing")
    mode.add_argument("--start-afresh", action="store_true", help="discard an earlier unfinished attempt")
    parser.add_argument("--from-source", action="store_true",
                        help="build the observed data again from the study files, not from the live Store")
    parser.add_argument("--hold", action="store_true",
                        help="stop before publishing; the same command without it publishes the finished Store")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from ogstores import release

    args = parse_args(argv)
    root = paths.artifact_root()
    locks = release.ReleaseLocks(root)
    try:
        paths.require_valid_store_id(args.store_id)  # it names the lock file
        locks.acquire(args.store_id)
        record = recomplete(args.store_id, artifact_root=root, dry_run=args.dry_run,
                            start_afresh=args.start_afresh, from_source=args.from_source, hold=args.hold)
    except (register.RegisterError, release.ReleaseInProgressError, run.StepExecutionError, ValueError,
            bundle.NotBuildableError) as exc:
        print(f"recomplete: {exc}", file=sys.stderr)
        return 1
    except staged_publication.Interrupted as exc:
        # A recipe with a `release_revision` is a corrected rebuild, whose publication its operator finishes.
        pending = exc.state == staged_publication.PENDING
        print(f"recomplete: {register.awaiting_operator(exc.store_id) if pending else exc.describe()}", file=sys.stderr)
        return 130
    finally:
        locks.release_all()
    if record is not None:
        print(f"recomplete: published {record['observed']['release_id']}, replacing "
              f"{record[BLOCK]['source_release_id']}, archived at {record['replaced']['archive']}; "
              f"validation {record['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
