"""Publish a same-ID correction the owner accepted, through the registry (#626; ADR 0045, 17 Dec 2026).

A correction's candidate is built and proved outside the registry, by the
engine's splice of an unregistered intermediate completion and one or more
Increments (opengwas/opengwasdb#596), and staged beside the published Store
as a reflink copy. The owner accepts it in an acceptance record
(`ogstores.correction_review.load_acceptance`). This route publishes it:

    pixi run publish-correction OGS-00011 \\
        --staged <artifact root>/OGS-00011/store.opengwasdb.correction \\
        --acceptance <path>/correction-acceptance.yaml

One call, under the release's run lock:

1. refuses, before writing anything: what a killed run or an unfinished
   completion left beside the Store, a pending publication, a staged release
   that is missing or not beside the Store, an acceptance record that is not
   read strictly, a physical release, intermediate or link that is not the
   accepted one (`correction_review.review`: identities, the candidate's
   content digest, every link's Analysis map against the map expected from
   its source, drop list and Increment manifest, same-ID links only, and each
   link's full engine proof and its scope), a live parent not bound to the
   registered release by fingerprint (`correction_review.registered_parent`),
   a Release Bundle that does not describe the candidate by id
   (`correction_review.bundle_agreement`; an owner-accepted unrecorded opt-out
   of per-variant N is a named deviation), a `release_id` the Store has
   served, and a runtime that is not the locked engine. The candidate is
   sealed read-only before the review digests it (`release_identity.seal`);
   a refusal gives back only the write bits that seal took, and a refusal
   before it changes no mode;
2. copies `records/` to a snapshot, moves the staged release to
   `store.opengwasdb.partial`, records the review as the `correction` step,
   with the post steps the candidate holds (`post_steps_held`), stages the
   derived `work/` files the corrected bundle gives (`work/correction-<UTC>/`,
   fsynced with its directory entry before the marker names it), and runs the recipe's planned `validate` step
   of the completion phase on it: the registry's own verdict, apart from the
   producer's;
3. refuses any validation error, any warning the acceptance record does not
   accept by its exact message, and any skip it does not accept by rule;
4. writes `publication.json`, whose identity binds the candidate's release_id,
   fingerprint and content digest and marks it a correction, sealed, with the
   staged `work/` files, and hands it to `register.complete_publication` with
   the seal: the engine's identity and the seal are checked in place of a
   second digest, the replaced Store is archived under `replaced/<UTC>/` with
   its records and Validation Record, the new Store's files get their write
   bit back, and the `work/` files are replaced. The new Validation Record's
   and completion register record's `correction` block keeps the acceptance by
   value (the lineage, the proof evidence, the accepted warnings and the
   erratum), names the correction as the completion phase's producer, and
   records the new `work/` files' sha256. The register record's inputs are
   the correction and validate records.

Until the marker exists, any failure puts `records/` and the staged release
back as they were. From then on recovery is manual and confined to the Store
(ADR 0045's amendment): a correction's marker is finished only on its
operator's word, `pixi run release <id> --recover-publication`, which
re-verifies the staged or live Store against the marker's digest first. No
other Store and no Analysis Catalog version is touched; the catalogue is
rebuilt forward afterwards (`pixi run catalog`).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from ogstores import (
    bundle, correction_review, engine, manifest, paths, post_additions, register, release_identity, run, runtime,
    staged_publication,
)
from ogstores.plan import COMPLETION_PHASE, REGISTER_STEPS, Step, plan
from ogstores.store_size import store_size_on_disk

#: The step record the review leaves in `records/`.
CORRECTION_STEP: str = "correction"


class CorrectionPublicationRefused(register.RegisterError):
    """The correction is not published; the published Store and its records are as they were."""


@dataclass(frozen=True)
class _Publication:
    bundle: bundle.Bundle
    root: Path
    staged: Path
    acceptance: correction_review.Acceptance
    review: correction_review.Review
    review_seconds: float
    replaced_register: dict[str, Any]
    validate_step: Step
    stamp: str
    argv: list[str]
    deviations: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    seal: release_identity.Seal | None = None


def _validate_step(b: bundle.Bundle, root: Path) -> Step:
    """The recipe's planned `validate` step of its completion phase: a correction publishes a completed Store."""
    steps = [step for step in plan(b, artifact_root=root) if step.phase == COMPLETION_PHASE]
    if not steps:
        raise CorrectionPublicationRefused(f"{b.store_id}'s Build Recipe plans no completion phase to validate in")
    name = register.phase_validate_step(steps)
    for step in steps:
        if step.name == name:
            return step
    raise CorrectionPublicationRefused(f"{b.store_id}'s Build Recipe plans no {name!r} step")


def _replaced_register(store_id: str, root: Path) -> dict[str, Any]:
    """The register record of the published release: the completion phase's when it has one, else the build's."""
    for phase in (COMPLETION_PHASE, "build"):
        path = paths.record_path(store_id, REGISTER_STEPS[phase], root=root)
        if os.path.lexists(path):
            record = run.read_record(path)
            inputs = (record or {}).get("inputs")
            if not isinstance(inputs, list) or not all(isinstance(i, str) for i in inputs):
                raise CorrectionPublicationRefused(f"{path} names no records it registered (`inputs` is {inputs!r})")
            return dict(record or {})
    raise CorrectionPublicationRefused(f"{store_id} has no register record for the release it would replace")


def _prepare(b: bundle.Bundle, staged: Path, acceptance_path: Path, root: Path, lock: Path | None,
             runner: Any, argv: list[str]) -> _Publication:
    store_id = b.store_id
    staged_publication.refuse_leftovers(
        store_id, root, CorrectionPublicationRefused, staged=staged, action="publishing a correction",
    )
    store_p = paths.store_path(store_id, root=root)
    if staged.parent != store_p.parent or staged.name in {
        store_p.name, paths.partial_store_path(store_id, root=root).name, paths.backup_store_path(store_id, root=root).name,
    }:
        raise CorrectionPublicationRefused(
            f"{staged} is not a staged release of {store_id}: one is a directory of its own beside the published "
            f"Store, in {store_p.parent}, so publishing it is a rename")
    if not staged.is_dir() or staged.is_symlink():
        raise CorrectionPublicationRefused(f"there is no staged release at {staged}: nothing to publish")
    if not store_p.is_dir():
        raise CorrectionPublicationRefused(f"{store_id} has no published Store at {store_p} to replace")
    try:
        acceptance = correction_review.load_acceptance(acceptance_path)
        if acceptance.store_id != store_id:
            raise correction_review.CorrectionReviewRefused(f"the acceptance record is {acceptance.store_id}'s")
        for item in acceptance.proof:
            item.read_bytes()
        # Read-only from here, under the run lock: the digest the review takes is the one published,
        # and the rename is checked against this seal instead of digesting 193 GB again.
        sealed = release_identity.seal(staged)
    except (correction_review.CorrectionReviewRefused, release_identity.ReleaseIdentityError, OSError) as exc:
        raise CorrectionPublicationRefused(f"Refused to publish {staged} over {store_id}: {exc}. Nothing was written.") from exc
    # From here a refusal gives back the write bits this seal took, and only those: nothing before it
    # changed a mode, so a refused path that is not a staged release keeps every mode it had (#619 review 2).
    try:
        started = time.monotonic()
        reviewed = correction_review.review(acceptance, live=store_p, staged=staged, runner=runner)
        review_seconds = time.monotonic() - started
        agreement = correction_review.bundle_agreement(
            b, reviewed.candidate, unrecorded=acceptance.unrecorded_exclusions, physical_rows=physical_rows(staged))
        bound, lineage_deviations = correction_review.registered_parent(
            reviewed.infos["parent"], bundle.registered_release_id(b), acceptance.registered)
        problems, deviations = [*bound, *agreement.errors], [*lineage_deviations, *agreement.deviations]
        if problems:
            raise correction_review.CorrectionReviewRefused(
                f"the candidate is not bound to the registry: " + "; ".join(problems))
        release_identity.require_unclaimed(b, root, acceptance.candidate.release_id, runner=runner)
        replaced_register = _replaced_register(store_id, root)
        validate_step = _validate_step(b, root)
        try:
            runtime.verify_runtime_for_releases(
                [(root, store_id, validate_step.name)], registry_root=b.root.parent, lock=lock)
        except runtime.RuntimeGuardError as exc:
            raise CorrectionPublicationRefused(f"the runtime that would validate it is refused: {exc}") from exc
    except BaseException as exc:
        release_identity.unseal(staged, sealed)
        if isinstance(exc, (correction_review.CorrectionReviewRefused, release_identity.ReleaseIdentityError, OSError)):
            raise CorrectionPublicationRefused(
                f"Refused to publish {staged} over {store_id}: {exc}. Nothing was written.") from exc
        raise
    return _Publication(b, root, staged, acceptance, reviewed, review_seconds, replaced_register, validate_step,
                        register.unused_archive_stamp(store_id, root), argv, tuple(deviations),
                        tuple(agreement.notes), sealed)


def physical_rows(staged: Path) -> dict[str, dict[str, str]]:
    """The staged release's own `analyses.tsv` rows by Analysis id, read once.

    The engine reports no per-Analysis sample size or scope, so this one table
    is read from the release itself, which the run holds under its release
    lock. The engine quotes cells as CSV, so they are read as CSV. An id on
    two rows is refused.
    """
    import csv
    import io

    try:
        text = (staged / "analyses.tsv").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise correction_review.CorrectionReviewRefused(f"cannot read {staged}/analyses.tsv: {exc}") from exc
    rows: dict[str, dict[str, str]] = {}
    for row in csv.DictReader(io.StringIO(text, newline=""), delimiter="\t"):
        analysis_id = row.get("analysis_id") or ""
        if analysis_id in rows:
            raise correction_review.CorrectionReviewRefused(f"{staged}/analyses.tsv holds {analysis_id!r} twice")
        rows[analysis_id] = row
    return rows


def post_steps_held(steps: list[Step], candidate: Path) -> list[str]:
    """The planned post steps whose output the candidate holds, sorted: the ones its accepted splices ran.

    Read from the tree by `stat` alone, opening no Store file (ADR 0023): the
    Rho Matrix and each Indexed Variant Subset under a `data.zarr`, the Clumps
    under the Top-Hit Index, the Top-Hit Index, and `overview.html`. Recorded
    as the correction's `post_steps`, so a post step the recipe declares later
    is new work (`post_additions.uncovered_post_steps`, #619 review 2).
    """
    roots = [candidate / "data.zarr", candidate / "dense" / "data.zarr"]

    def held(step: Step) -> bool:
        base = post_additions.base_name(step.name)
        if base == post_additions.OVERVIEW_STEP:
            return (candidate / "overview.html").is_file()
        if base == "rho":
            return any((r / "rho").is_dir() for r in roots)
        if base == "clump":
            return any(any(r.glob("top_hits/*/clumps")) for r in roots)
        if base == "top-hits":
            return any((r / "top_hits").is_dir() for r in roots)
        if base.startswith(post_additions.INDEXED_SUBSET_STEP_PREFIX):
            name = base[len(post_additions.INDEXED_SUBSET_STEP_PREFIX):]
            return any((r / "indexed_subsets" / name).is_dir() for r in roots)
        return False

    return sorted(step.name for step in steps
                  if (post_additions.is_addable(step.name) or post_additions._is_overview(step.name)) and held(step))


def _correction_record(p: _Publication) -> dict[str, Any]:
    """The `correction` step record: the review the route ran, as a `run.StepResult`."""
    store_id, root = p.bundle.store_id, p.root
    reviewer = engine.identify()
    now = run.utc_timestamp()
    result = run.StepResult(
        step=CORRECTION_STEP, store_id=store_id, exit_code=0, success=True, start_time=now, end_time=now,
        elapsed_seconds=round(p.review_seconds, 3), argv=list(p.argv), planned_argv=list(p.argv),
        inputs=[str(p.acceptance.path), *(str(f.path) for f in p.acceptance.proof)], outputs=[str(p.staged)],
        opengwasdb_rev=reviewer.commit, opengwasdb_version=reviewer.version, opengwasdb_executable=reviewer.executable,
        stdout=json.dumps({"map": len(p.review.map), "identity": p.review.identity}, sort_keys=True), stderr="",
        record_path=str(paths.record_path(store_id, CORRECTION_STEP, root=root)),
    )
    completion = [step for step in plan(p.bundle, artifact_root=root) if step.phase == COMPLETION_PHASE]
    held = post_steps_held(completion, paths.partial_store_path(store_id, root=root))
    return {**result.to_dict(), "correction": p.acceptance.record(), post_additions.CORRECTION_POST_STEPS: held}


def _judge(record: Mapping[str, Any] | None, accepted: tuple[str, ...],
           accepted_skips: tuple[str, ...] = ()) -> tuple[str, list[str], list[str]]:
    """This run's verdict and warnings, and the warnings it carried as accepted; refuses anything else."""
    if record is None or record.get("exit_code") != 0 or record.get("success") is not True:
        try:
            payload = run.first_json_object(str((record or {}).get("stdout") or ""))
        except ValueError:
            payload = {}
        errors = [f"{f.get('rule')}: {f.get('message')}" for f in payload.get(register.VALIDATE_FINDINGS_KEY) or []
                  if isinstance(f, Mapping) and f.get("severity") == "error"]
        raise register.RegisterError(
            f"the staged correction fails validation ({len(errors)} error(s)): " + "; ".join(errors[:10])
            if errors else f"the validate step failed: {str((record or {}).get('stderr') or '')[-2000:]}")
    status, warnings, _errors = register.validate_verdict(dict(record))
    findings = json.loads(str(record.get("stdout"))).get(register.VALIDATE_FINDINGS_KEY) or []
    carried, refused = correction_review.judge_findings(findings, accepted, accepted_skips)
    if refused:
        raise register.RegisterError(
            f"the staged correction has {len(refused)} finding(s) the acceptance record does not accept: "
            + "; ".join(refused[:10]))
    return status, warnings, carried


def _observed(p: _Publication, status: str, validate_seconds: float) -> dict[str, Any]:
    """The corrected release's `observed` block: measured anew, never carried from the replaced release."""
    candidate = p.review.candidate
    observed: dict[str, Any] = {field: None for field in register.OBSERVED_FIELDS}
    observed.update({
        "format_version": candidate.get("format_version"),
        "n_analyses": candidate.get("n_analyses"),
        "n_variants": (candidate.get("provenance") or {}).get("n_variants"),
        "association_coverage": candidate.get("association_coverage"),
        "reference_assembly": candidate.get("reference_assembly"),
        "store_bytes": store_size_on_disk(paths.partial_store_path(p.bundle.store_id, root=p.root)),
        "build_elapsed_s": round(validate_seconds, 3),
        "validate_status": status,
        "completion_state": candidate.get("completion_state"),
        "release_id": candidate.get("release_id"),
    })
    return observed


def work_staging(store_id: str, stamp: str, root: Path) -> Path:
    """Where a correction's refreshed `work/` files wait until the transaction puts them in place."""
    return paths.work_dir(store_id, root=root) / f"correction-{stamp}"


def _stage_work(p: _Publication) -> dict[str, Any]:
    """The derived build manifest and exclusion audit of the corrected bundle, staged; their sha256 before and after.

    The bundle now describes the corrected release (`bundle_agreement`), so the
    `work/` files the Store's membership is compared with (`amendment`) are
    derived from it again, as the build's manifest job derives them, and
    `register.complete_publication` puts them in place inside the transaction.
    """
    store_id, root = p.bundle.store_id, p.root
    live = (paths.build_manifest_path(store_id, root=root), paths.build_manifest_sidecar_path(store_id, root=root))
    staging = work_staging(store_id, p.stamp, root)
    if os.path.lexists(staging):
        raise register.RegisterError(f"{staging} exists: an earlier correction's staged work files. Look before deleting")
    staging.mkdir(parents=True)
    new_manifest, new_sidecar = (staging / f.name for f in live)
    materialised = manifest.materialise_build_manifest(p.bundle.analyses_path, new_manifest, new_sidecar)
    audit = {**materialised.to_dict(), "source_manifest": str(p.bundle.analyses_path), "build_manifest": str(live[0])}
    register.write_text_atomically(json.dumps(audit, indent=2) + "\n", new_sidecar)
    files = {}
    for path in live:
        if not path.is_file():
            raise register.RegisterError(f"{path} is missing: the published Store's derived build manifest")
        files[path.name] = {"before": _sha256(path), "after": _sha256(staging / path.name)}
    # Durable before the marker names them: a crash must not keep the marker and lose these (#619 review 2).
    for path in live:
        _fsync_file(staging / path.name)
    run.fsync_dir(staging)
    run.fsync_dir(staging.parent)
    return {"staged": str(staging), "files": files}


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _assemble(p: _Publication, validate_record: Mapping[str, Any], status: str, warnings: list[str],
              carried: list[str], snapshot: Path, work: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    store_id, root = p.bundle.store_id, p.root
    correction_p = paths.record_path(store_id, CORRECTION_STEP, root=root)
    correction_record = run.read_record(correction_p) or {}
    last = ((p.review.candidate.get("provenance") or {}).get("lineage") or [{}])[-1]
    wrote = engine.EngineIdentity(
        executable="the producer recorded in the candidate's lineage", commit=run.UNAVAILABLE,
        version=str(last.get("opengwasdb_version") or run.UNAVAILABLE))
    # The correction is the completion phase's producer: its register record names the review, which
    # stands where `complete` would, and the validate run on it; not the replaced build phase's records.
    validate_p = paths.record_path(store_id, p.validate_step.name, root=root)
    inputs = [str(correction_p), str(validate_p)]
    block = {
        **p.acceptance.record(),
        "record": str(correction_p),
        "staged": str(p.staged),
        "release_id": p.review.candidate["release_id"],
        "replaced_release_id": p.acceptance.parent.release_id,
        "carried_warnings": list(carried),
        "deviations": list(p.deviations),
        "reconciled": list(p.notes),
        "producer": CORRECTION_STEP,
        "manifest_sha256": work["files"][paths.build_manifest_path(store_id, root=root).name]["after"],
        "exclusions_sha256": work["files"][paths.build_manifest_sidecar_path(store_id, root=root).name]["after"],
    }
    validation, marker = staged_publication.republication(
        b=p.bundle, root=root, phase=COMPLETION_PHASE, stamp=p.stamp, snapshot=snapshot, now=run.utc_timestamp(),
        status=status, warnings=list(warnings), validator=register.recorded_engine(validate_record), wrote_store=wrote,
        engines=register.engines_of([(CORRECTION_STEP, correction_record), (p.validate_step.name, validate_record)]),
        observed=_observed(p, status, float(validate_record.get("elapsed_seconds") or 0.0)),
        inputs=inputs, blocks={"correction": block},
    )
    # Recovery publishes the staged release only while it is these bytes, and only on its operator's word.
    marker["identity"] = {**p.review.identity, release_identity.CORRECTION: True}
    marker[release_identity.SEALED] = p.seal.marker_spec() if p.seal is not None else False
    marker[register.CORRECTION_WORK] = dict(work)
    return validation, marker


def publish_correction(
    store_id: str, staged: Path | str, acceptance: Path | str, *, registry_root: Path | str | None = None,
    artifact_root: Path | str | None = None, lock: Path | None = None, runner: Any = None,
    argv: list[str] | None = None,
) -> dict[str, Any]:
    """Publish the accepted correction staged at `staged` over `store_id`'s published Store.

    Returns the Validation Record written. Raises `CorrectionPublicationRefused`,
    having left the published Store, `records/` and `validation.yaml` as they
    were and the staged release where it was. The caller holds the release lock.
    """
    paths.require_valid_store_id(store_id)
    root = Path(artifact_root) if artifact_root is not None else paths.artifact_root()
    staged = Path(staged)
    b = bundle.load(store_id, registry_root=registry_root)
    if register.load_publication_marker(store_id, root) is not None:
        raise CorrectionPublicationRefused(
            f"{paths.publication_marker(store_id, root=root)} is a pending publication: "
            f"{register.awaiting_operator(store_id)}. Nothing was written.")
    # `_prepare` gives back what its own seal took if it refuses; nothing else here changes a mode.
    p = _prepare(b, staged, Path(acceptance), root, lock, runner,
                 argv or ["publish-correction", store_id, "--staged", str(staged), "--acceptance", str(acceptance)])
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
        if p.seal is not None:
            release_identity.unseal(staged, p.seal)
        shutil.rmtree(work_staging(store_id, p.stamp, root), ignore_errors=True)

    def work(snapshot: Path) -> Mapping[str, Any]:
        # The bytes were digested in review, sealed; a rename keeps them, and `complete_publication`
        # checks the seal and the engine's identity before it publishes (`release_identity.verify_sealed`).
        staged_work = _stage_work(p)
        run.write_record_atomically(_correction_record(p), paths.record_path(store_id, CORRECTION_STEP, root=root))
        run.execute_step(p.validate_step, store_id, artifact_root=root, check=False)
        validate_record = run.load_record(store_id, p.validate_step.name, root=root)
        status, warnings, carried = _judge(validate_record, p.acceptance.accepted_warnings,
                                           p.acceptance.accepted_skips)
        validation, marker = _assemble(p, validate_record or {}, status, warnings, carried, snapshot, staged_work)
        published["validation"] = validation
        return marker

    def refuse(exc: register.RegisterError, notes: str) -> CorrectionPublicationRefused:
        return CorrectionPublicationRefused(
            f"Refused to publish {staged} over {store_id}: {exc}\nNothing was published: the published Store, "
            f"records/ and validation.yaml are as they were, and the staged release is back at its path.{notes}")

    staged_publication.publish(staged_publication.Staging(
        store_id=store_id, root=root, stamp=p.stamp, stage=stage, unstage=unstage, work=work, refuse=refuse,
        evidence=lambda: [staged_publication.Evidence(
            validate_p, paths.work_dir(store_id, root=root) / f"publish-correction-refused-{p.stamp}-validate.json",
            "validate record")],
        clear=(validate_p, paths.record_path(store_id, CORRECTION_STEP, root=root)),
        boundaries=("correction-snapshot-taken", "correction-staged"),
        finish=lambda: register.complete_publication(store_id, root, by=register.BY_OWN_RUN, sealed=p.seal),
    ))
    return published["validation"]


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="publish-correction",
        description="Publish a same-ID correction the owner accepted, staged beside the published Store (#626).")
    parser.add_argument("store_id", help="the registered Store, e.g. OGS-00011")
    parser.add_argument("--staged", required=True, type=Path, help="the candidate, a directory beside the published Store")
    parser.add_argument("--acceptance", required=True, type=Path, help="the owner's acceptance record (YAML)")
    parser.add_argument("--artifact-root", type=Path, help="the Artifact Root (default: the configured one)")
    parser.add_argument("--registry-root", type=Path, help="the registry's stores/ (default: this checkout's)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    from ogstores import release

    args = parse_args(argv)
    root = args.artifact_root or paths.artifact_root()
    locks = release.ReleaseLocks(root)
    try:
        locks.acquire(args.store_id)
    except release.ReleaseInProgressError as exc:
        print(f"publish-correction: {exc}", file=sys.stderr)
        return 1
    try:
        record = publish_correction(args.store_id, args.staged, args.acceptance, artifact_root=root,
                                    registry_root=args.registry_root, argv=["publish-correction", *(argv or sys.argv[1:])])
    except register.RegisterError as exc:
        print(f"publish-correction: {exc}", file=sys.stderr)
        return 1
    finally:
        locks.release_all()
    block = record["correction"]
    print(f"publish-correction: published {block['release_id']} as {args.store_id}, replacing "
          f"{block['replaced_release_id']}, archived at {record['replaced']['archive']}; validation {record['status']}, "
          f"carried warnings {len(block['carried_warnings']) or 'none'}, deviations {block['deviations'] or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
