"""Publish a staged Increment and replay its durable marker (ADR 0045 §6–7)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from ogstores import (
    amendment, bundle, directory_exchange, engine, increment, increment_plan, index, kept_steps, manifest, paths, record_files,
    register, release_identity, run, staged_publication,
)
from ogstores.increment_recovery import (
    IncrementPublicationRefused, REGISTER_STEP, bundle_files, check_target, copy_file, digest,
    prepared_paths, step_records_sha256, store_inode, verify_recovery, verify_work_only_orphan, walk_error, work_paths,
)
from ogstores.increment_plan import same_but_build_workers
from ogstores.plan import COMPLETION_PHASE
from ogstores.release import ReleaseLocks
from ogstores.source_record import SourceRecordError, cpra_naming_identity
from ogstores.store_info import run_engine_json

INCREMENT_PUBLICATION_BOUNDARIES = (
    "increment-work-prepared",
    "publication-started",
    "marker-written",
    "store-set-aside",
    "store-published",
    "old-store-archived",
    "old-records-archived",
    "old-record-archived",
    "increment-bundle-exchanged",
    "increment-work-1-written",
    "increment-work-2-written",
    "record-written",
    "register-record-written",
    "marker-removed",
)


def _verified_record(path: Path, store_id: str) -> dict[str, Any]:
    digest(path)
    record = run.read_record(path)
    if (
        record is None or record.get("success") is not True or record.get("exit_code") != 0
        or record.get("store_id") != store_id or record.get("step") != path.stem
        or record.get("record_path") != str(path)
    ):
        raise IncrementPublicationRefused(f"{path} is not a successful Increment Step Record")
    elapsed = record.get("elapsed_seconds")
    if type(elapsed) not in (int, float) or not 0 <= elapsed < float("inf"):
        raise IncrementPublicationRefused(f"{path} has no valid elapsed time")
    return record


def _kept(
    b: bundle.Bundle, change: increment.Increment, root: Path, step: run.Step, record: dict[str, Any],
    wrote: engine.EngineIdentity,
) -> bool:
    """Whether a review keeps this step, run by another engine, for the splice's engine (`kept_steps`)."""
    named = run._INCREMENT_NAME.fullmatch(step.name)
    accepted = (change.document.get("acceptance") or {}).get("content_sha256")
    try:
        return named is not None and kept_steps.is_kept(
            b.store_id, change.number, accepted, named.group(2), record.get("opengwasdb_rev"), wrote.commit, root)
    except kept_steps.KeptStepsError as exc:
        raise IncrementPublicationRefused(str(exc)) from exc


def _check_recorded_steps(
    b: bundle.Bundle, change: increment.Increment, root: Path, source_format: str,
    records: dict[str, dict[str, Any]], splice: dict[str, Any],
) -> None:
    """Every Step Record is the plan's step, run by the splice's engine, or kept by a review (ADR 0045 §6).

    The comparison is exact, but for the `--n-workers` a run gave an Increment's build
    (`increment_plan.same_but_build_workers`). The plan already names the private `.partial` destination, and
    `register.check_argv_drift` is not used: it rewrites `.partial` in every executed token
    and so would accept a changed canonical input, such as `--increment-of`, spelt as the
    staged alias. Only the executable differs: the engine path the Step verified.
    """
    try:
        steps = increment_plan.plan_increment(b, change.number, root, source_format=source_format).steps
    except ValueError as exc:
        raise IncrementPublicationRefused(f"the accepted Increment no longer plans: {exc}") from exc
    if [step.name for step in steps] != list(records):
        raise IncrementPublicationRefused(
            f"the Step Records {sorted(records)} are not the planned steps {[step.name for step in steps]}"
        )
    wrote = register.recorded_engine(splice)
    for step in steps:
        record = records[step.name]
        if step.argv[1] == "check-observed-view":
            try:
                # The payload is the verdict: matching argv and success metadata prove nothing about it.
                register.require_passing_observed_view_check(b.store_id, record, Path(record["record_path"]))
            except register.ObservedViewCheckError as exc:
                raise IncrementPublicationRefused(str(exc)) from exc
        if register.recorded_engine(record) != wrote and not _kept(b, change, root, step, record, wrote):
            raise IncrementPublicationRefused(f"{step.name} did not run under the splice engine")
        argv = record.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(token, str) for token in argv):
            raise IncrementPublicationRefused(f"the Step Record {step.name} has no argv of text tokens")
        argv = list(argv)
        if argv[0] == record.get("opengwasdb_executable"):
            argv[0] = step.argv[0]
        # An interrupted build or completion is resumed by the engine's own command, derived
        # from this plan alone (`run.increment_resume_argv`, #647): that command, and no other,
        # and only where the record's own plan is this one.
        resumed = (
            run.increment_resume_argv(step, step.outputs[0])
            if run.increment_resumes(step) and step.outputs else None
        )
        planned = record.get("planned_argv")
        # Only an Increment build's `--n-workers` may differ from the plan: a run gives it (opengwasdb-stores-643).
        if not same_but_build_workers(argv, step.argv) and (
            resumed is None or not same_but_build_workers(argv, resumed)
            or not same_but_build_workers(planned, step.argv)
        ):
            raise IncrementPublicationRefused(
                f"the Step Record {step.name} differs from its plan:\n"
                f"  Planned:  {' '.join(step.argv)}\n  Executed: {' '.join(argv)}"
                + ("" if resumed is None or not same_but_build_workers(argv, resumed)
                   else f"\n  Recorded plan: {planned!r}")
            )


def _check_splice(
    b: bundle.Bundle, change: increment.Increment, root: Path, publish: Path,
    staged: Path, register_path: Path, records: dict[str, dict[str, Any]],
) -> tuple[dict, dict, str, list[str]]:
    splice = next(reversed(records.values()))
    try:
        started = datetime.fromisoformat(splice["start_time"])
        if started.tzinfo is None:
            raise ValueError("no timezone")
        report = json.loads(splice["stdout"])
    except (KeyError, TypeError, ValueError) as exc:
        raise IncrementPublicationRefused("the splice Step Record has invalid start time or report") from exc
    for file in (publish, register_path):
        if file.stat().st_mtime > started.timestamp():
            raise IncrementPublicationRefused(f"the published parent {file} changed after the splice started")
    argv = splice.get("argv")
    identity = register.recorded_engine(splice)
    if (
        not isinstance(argv, list) or argv[1:4] != ["splice-release", str(publish), str(staged)]
        or argv[0] not in {"opengwasdb", identity.executable}
        or "--plan" in argv or "--prove-only" in argv or not engine.is_exact_commit_hash(identity.commit)
        or not Path(identity.executable).is_absolute()
    ):
        raise IncrementPublicationRefused("the splice Step Record names no exact engine execution on this parent")
    install = engine.executable_install_record(identity.executable)
    if engine.identify(identity.executable) != identity or install is None or install.stat().st_mtime > started.timestamp():
        raise IncrementPublicationRefused("the mounted splice engine does not match its recorded install")
    if (
        not isinstance(report, dict)
        or report.get("source") != str(publish) or report.get("destination") != str(staged)
        or any(
            not isinstance(report.get(key), list)
            or any(not isinstance(item, str) for item in report[key])
            or len(report[key]) != len(set(report[key]))
            for key in ("added", "dropped")
        )
    ):
        raise IncrementPublicationRefused("the splice report does not name this parent, destination, and membership")
    old, new = [
        run_engine_json([identity.executable, "info", str(path), "--format", "json", "--fingerprint"])
        for path in (publish, staged)
    ]
    for info in (old, new):
        if (
            info.get("store_id") != b.store_id
            or info.get("primary_layout") != b.layout
            or info.get("completion_state") != "reference_completed"
            or info.get("association_coverage") != b.association_coverage
            or not isinstance(info.get("release_id"), str) or not info["release_id"]
            or type(info.get("n_analyses")) is not int or info["n_analyses"] < 1
        ):
            raise IncrementPublicationRefused(f"the parent and staged releases must be completed {b.layout} releases for {b.store_id}")
    _check_recorded_steps(b, change, root, str(old.get("format_version")), records, splice)
    registered_parent = (b.validation or {}).get("observed") or {}
    if any(
        registered_parent[key] != old[key]
        for key in ("release_id", "format_version")
        if registered_parent.get(key) is not None
    ):
        raise IncrementPublicationRefused("the published parent and canonical Validation Record disagree")
    provenance = new.get("provenance")
    lineage = provenance.get("lineage") if isinstance(provenance, dict) else None
    last = lineage[-1] if isinstance(lineage, list) and lineage else None
    parent_identity = {"source_release_id": old.get("release_id"), "source_fingerprint": old.get("fingerprint")}
    valid_fp = (
        isinstance(old.get("fingerprint"), dict)
        and isinstance(old["fingerprint"].get("sha256"), str)
        and len(old["fingerprint"]["sha256"]) == 64
    )
    if (
        not valid_fp or not isinstance(last, dict)
        or any(last.get(key) != wanted or report.get(key) != wanted for key, wanted in parent_identity.items())
    ):
        raise IncrementPublicationRefused("the staged lineage and splice report disagree with the parent release or fingerprint")
    formats = old.get("format_version"), new.get("format_version")
    supported = {
        ("0.3.0", "0.3.0"), ("0.3.0", "0.3.1"), ("0.3.1", "0.3.1"), ("0.4.0", "0.4.0"),
    }
    if (
        formats not in supported or old["n_analyses"] != report.get("n_analyses_before")
        or new["release_id"] == old["release_id"] or report.get("release_id") != new["release_id"]
        or any(key not in last or last[key] != report.get(key) for key in ("increment_release_id", "added", "dropped"))
    ):
        raise IncrementPublicationRefused("staged release identity, format, or membership differs from the splice report")
    try:  # nor any release_id the Store served before, archived ones included (#627);
        # the live parent is the one this route's engine identified above
        release_identity.require_unclaimed(b, root, new["release_id"], live=old)
    except release_identity.ReleaseIdentityError as exc:
        raise IncrementPublicationRefused(str(exc)) from exc
    if formats == ("0.4.0", "0.4.0"):
        _verify_cpra(change, old, new, last)
    if errors := amendment.increment_changes(b, change.number, root, splice_report=report):
        raise IncrementPublicationRefused("\n".join(errors))
    if b.layout == "dense" and report["added"]:
        try:
            increment.increment_rows(report, last)
        except increment.IncrementError as exc:
            raise IncrementPublicationRefused(str(exc)) from exc
    if missing := set(change.document.get("require_added", [])) - set(report["added"]):
        raise IncrementPublicationRefused(f"splice did not add required Analyses {sorted(missing)}")
    status, warnings, errors = register.validate_verdict({**splice, "stdout": json.dumps(report.get("validate"))})
    if errors:
        raise IncrementPublicationRefused("splice validation failed: " + "\n".join(errors))
    inherited = (b.validation or {}).get("warnings", [])
    if not isinstance(inherited, list) or any(not isinstance(item, str) for item in inherited):
        raise IncrementPublicationRefused("the replaced Validation Record has malformed warnings")
    accepted = set(inherited) | {item["message"] for item in change.document.get("accepted_warnings") or []}
    if unexpected := sorted(set(warnings) - accepted):
        raise IncrementPublicationRefused("unaccepted splice warnings: " + "\n".join(unexpected))
    return new, report, status, warnings



def _verify_cpra(change: increment.Increment, old: dict, new: dict, last: dict) -> None:
    """Bind the accepted pins to parent, candidate, and bytes consumed by the splice."""
    try:
        attestation = json.loads((change.root / increment.SOURCE_RECORD_FILE).read_text(encoding="utf-8"))
        parent_provenance = old["provenance"]
        parent_cpra = cpra_naming_identity(parent_provenance)
        staged_cpra = cpra_naming_identity(new["provenance"])
        expected = {
            "store_id": old["store_id"],
            "format_version": old["format_version"],
            "release_id": old["release_id"],
            "source_fingerprint": old["fingerprint"],
            "cpra_normal_form": old["cpra_normal_form"],
            "dbsnp": parent_cpra,
            "ld_panel_digest": parent_provenance["completion"]["ld_panel_digest"],
        }
        consumed = last["cpra_reference_inputs"]
        byte_genome = parent_provenance["reference_sequence"]["sha256"]
        consumed_dbsnp = {key: value for key, value in consumed.items() if key.startswith("dbsnp/")}
        if (
            any(attestation.get(key) != value for key, value in expected.items())
            or consumed_dbsnp != attestation["dbsnp_inputs"] or consumed["byte_genome"] != byte_genome
            or new.get("cpra_normal_form") != old["cpra_normal_form"] or staged_cpra != parent_cpra
        ):
            raise IncrementPublicationRefused("the CPRA splice differs from the accepted reference inputs")
    except (AttributeError, KeyError, OSError, SourceRecordError, TypeError, ValueError) as exc:
        raise IncrementPublicationRefused("the CPRA splice has incomplete reference input evidence") from exc


def _sync_tree(root: Path) -> None:
    for directory, _, files in os.walk(root, topdown=False, onerror=walk_error):
        for name in files:
            with (Path(directory) / name).open("rb") as file:
                os.fsync(file.fileno())
        run.fsync_dir(Path(directory))


def _probe_exchange(registry: Path, canonical: Path) -> None:
    if canonical.is_mount() or canonical.stat().st_dev != (registry / ".staging").stat().st_dev:
        raise IncrementPublicationRefused("the canonical bundle and staged bundle must share an exchangeable filesystem")
    with tempfile.TemporaryDirectory(prefix=".exchange-", dir=registry) as first:
        with tempfile.TemporaryDirectory(prefix=".exchange-", dir=registry / ".staging") as second:
            if not directory_exchange.exchange(Path(first), Path(second)):
                raise IncrementPublicationRefused("the registry filesystem does not support atomic directory exchange")


def _write_prepared_work(
    b: bundle.Bundle, folded: Path, staging: Path, live_work: tuple[Path, Path],
) -> tuple[manifest.BuildManifestResult, dict]:
    (staging / "old").mkdir()
    (staging / "new").mkdir()
    new_manifest, new_sidecar = [staging / "new" / file.name for file in live_work]
    materialised = manifest.materialise_build_manifest(folded / "analyses.tsv", new_manifest, new_sidecar)
    # Derivation belongs to the folded bundle. Its final audit provenance names
    # the published canonical files, as the ordinary manifest job would.
    audit = {
        **materialised.to_dict(),
        "source_manifest": str(record_files.plain(b.analyses_path)),
        "build_manifest": str(live_work[0]),
    }
    register.write_text_atomically(json.dumps(audit, indent=2) + "\n", new_sidecar)
    work = {}
    for file in live_work:
        before = digest(file)
        old = staging / "old" / file.name
        copy_file(file, old)
        if digest(old) != before:
            raise IncrementPublicationRefused(f"{file} changed while preparing the publication")
        work[file.name] = {"before": before, "after": digest(staging / "new" / file.name)}
    return materialised, work


def _records(
    store_id: str, change: increment.Increment, root: Path, register_path: Path,
) -> tuple[dict, dict[str, dict], dict]:
    number = increment.directory_name(change.number)
    prior = run.read_record(register_path)
    if (
        prior is None or prior.get("success") is not True or prior.get("step") != REGISTER_STEP
        or not isinstance(prior.get("inputs"), list) or not prior["inputs"]
        or any(not isinstance(path, str) for path in prior["inputs"])
    ):
        raise IncrementPublicationRefused(f"{register_path} is not a successful previous completion register record")
    suffixes = ("build", "complete", "observed-view-check", "splice") if change.admits_rows else ("splice",)
    records = {}
    for suffix in suffixes:
        path = paths.record_path(store_id, f"increment-{number}-{suffix}", root)
        records[path.stem] = _verified_record(path, store_id)
    splice = next(reversed(records.values()))
    return prior, records, splice


def _superseding_entries(change: increment.Increment) -> dict[str, list[dict[str, Any]]]:
    """The replaced and re-admitted Analyses, one entry per id, apart from the drops (ADR 0046 §8, §11).

    Empty for an increment that declares neither, so its record is as before.
    """
    entries: dict[str, list[dict[str, Any]]] = {}
    for key, declared, fields in (
        ("replaced", change.replacements, ("fault", "issue", "repaired", "filter_evidence")),
        ("readmitted", change.readmissions, ("changed", "evidence", "never_admitted")),
    ):
        listed = [
            {"analysis_id": analysis_id, **{f: entry[f] for f in fields if f in entry}}
            for entry in declared for analysis_id in entry.get("analysis_ids") or []
        ]
        if listed:
            entries[key] = listed
    return entries


def _erratum(change: increment.Increment) -> Any:
    """The declared erratum, which lists every replacement by id (ADR 0046 §11)."""
    erratum = change.document.get("erratum")
    if change.replaced_ids and isinstance(erratum, dict):
        return {**erratum, "replaced": list(change.replaced_ids)}
    return erratum


def _axis_facts(b: bundle.Bundle, report: dict, last: dict) -> dict[str, Any]:
    """What a Dense splice did on the Store's fixed Variant Axis; nothing for a Hybrid (opengwasdb ADR 0125).

    For an add, each Analysis's rows with no place there (`increment.increment_rows`), the release
    note that sums them, and how many EAF Baselines the add filled. For a drop, the rows it left with
    no observed cell, and how many of those hold nothing at all.
    """
    if b.layout != "dense":
        return {}
    facts: dict[str, Any] = {}
    if report["added"]:
        rows = increment.increment_rows(report, last)
        facts = {"release_note": increment.axis_note(rows), increment.INCREMENT_ROWS_KEY: rows,
                 "eaf_baselines_filled": report.get("eaf_baselines_filled")}
    if report["dropped"]:
        facts |= {key: report["post_steps"].get(key) for key in ("n_rows_without_observation", "n_empty_rows")}
    return facts


def _receipt(
    b: bundle.Bundle, change: increment.Increment, root: Path, staged: Path, new: dict, report: dict,
    prior: dict, records: dict, work: dict, status: str, warnings: list[str],
) -> tuple[dict, dict]:
    stamp, now = register.unused_archive_stamp(b.store_id, root), run.utc_timestamp()
    archive = paths.replaced_dir(b.store_id, stamp, root)
    old_validation = b.validation or {}
    old_observed = old_validation.get("observed") or {}
    stages = [
        {"step": name, "record": rec["record_path"], "elapsed_s": rec["elapsed_seconds"]}
        for name, rec in records.items()
    ]
    elapsed = sum(step["elapsed_s"] for step in stages)
    counts = (
        "n_analyses_before", "n_analyses_after", "n_variants_before", "n_variants_after",
    )
    if any(type(report.get(key)) is not int or report[key] < 0 for key in counts):
        raise IncrementPublicationRefused("the splice report has incomplete Analysis or Variant counts")
    post = report.get("post_steps")
    if not isinstance(post, dict) or any(
        type(post.get(key)) is not int or post[key] < 0
        for key in ("n_associations", "n_top_hits")
    ):
        raise IncrementPublicationRefused("the splice report has incomplete post-step counts")
    name_changes = report.get("names")
    names = name_changes.get("changed") if isinstance(name_changes, dict) else None
    if not isinstance(names, list) or any(not isinstance(item, dict) for item in names):
        raise IncrementPublicationRefused("the splice report has no naming changes list")
    observed = {
        **old_observed,
        **{key: post.get(key) for key in ("n_associations", "n_loci_5e8", "n_unclumped_5e8")},
        "n_top_hits": {"5e-8": post["n_top_hits"]},
        "release_id": new["release_id"], "format_version": new["format_version"],
        "store_bytes": register.store_size_on_disk(staged),
        "n_analyses": new["n_analyses"], "n_variants": report["n_variants_after"],
        "build_elapsed_s": elapsed, "validate_status": status, "completion_state": new["completion_state"],
    }
    manifest_file, sidecar = work_paths(b.store_id, root)
    published = {
        **{key: report[key] for key in ("release_id", "source_release_id", "source_fingerprint", "increment_release_id")},
        "archive": str(archive),
        "published_at": now,
        "manifest_sha256": work[manifest_file.name]["after"],
        "exclusions_sha256": work[sidecar.name]["after"],
    }
    # A drop that changes the generated not-imputed declaration is recorded with the fold
    # it explains, in the declaration and so in the register's lineage entry (#618).
    declared = increment.not_imputed_change(b, change.number)
    if declared is not None:
        published[increment.NOT_IMPUTED_EVIDENCE_KEY] = declared
    published |= _axis_facts(b, report, new["provenance"]["lineage"][-1])
    entry = {
        **published,
        "increment": change.number,
        "bundle": str(change.root.relative_to(b.root)),
        "reason": change.document["reason"],
        "added": report["added"],
        "dropped": [dict(drop) for drop in change.drops],
        "erratum": _erratum(change),
        **_superseding_entries(change),
        **{key: report[key] for key in counts},
        "rsid_changes": sum(name.get("field") == "rsid" for name in names),
        "source_alid_changes": sum(name.get("field") == "source_alid" for name in names),
        "accepted_warnings": change.document.get("accepted_warnings", []),
        "steps": stages,
        "elapsed_s": elapsed,
        "phases": report.get("phases"),
    }
    history = old_validation.get("increments", [])
    if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
        raise IncrementPublicationRefused("the previous Validation Record has invalid Increment lineage")
    build_env = old_validation.get("build_environment") or {}
    engines = {}
    for ran in [*build_env.get("engines", []), *register.engines_of(records.items())]:
        key = ran["opengwasdb_commit"], ran["opengwasdb_version"]
        existing = engines.setdefault(key, {**ran, "steps": []})
        existing["steps"] = list(dict.fromkeys([*existing["steps"], *ran["steps"]]))
    wrote = register.recorded_engine(next(reversed(records.values())))
    _, marker = staged_publication.republication(
        b=b, root=root, phase=COMPLETION_PHASE, stamp=stamp, snapshot=None, now=now, status=status,
        warnings=warnings, validator=wrote, wrote_store=wrote,
        engines=list(engines.values()),
        observed=observed, inputs=[*prior["inputs"], *(step["record"] for step in stages)],
        blocks={"increments": [*history, entry]}, carried_validation=old_validation, carried_register=prior,
    )
    validation = yaml.safe_load(marker["validation_yaml"])
    if unexpected := set(validation.get("warnings", [])) - set(warnings) - set(old_validation.get("warnings", [])) - {
        item["message"] for item in change.document.get("accepted_warnings") or []
    }:
        raise IncrementPublicationRefused("unaccepted publication warnings: " + "\n".join(sorted(unexpected)))
    return marker, published


def _prepare_under_lock(
    b: bundle.Bundle, number: int, root: Path, registry: Path, accepted_digest: str,
    expected_splice: dict[str, Any] | None, expected_records: dict[str, str] | None = None,
) -> dict:
    change = increment.get(b, number)
    acceptance = change.document.get("acceptance")
    if (
        b.status != "validated" or change.status != "accepted" or not isinstance(acceptance, dict)
        or acceptance.get("content_sha256") != accepted_digest
        or increment.content_sha256(change.root) != accepted_digest
    ):
        raise IncrementPublicationRefused("the accepted Increment no longer matches the staged content digest")
    store_id = b.store_id
    store = paths.store_path(store_id, root)
    staged = paths.partial_store_path(store_id, root)
    register_path = paths.record_path(store_id, REGISTER_STEP, root)
    live_work = work_paths(store_id, root)
    for file in [store, staged, register_path, *live_work]:
        check_target(file, root)
    paths.require_local_stage_links(staged, root, writable=True)
    paths.require_local_stage_links(store, root, writable=True)
    if paths.backup_store_path(store_id, root).exists():
        raise IncrementPublicationRefused("a Store backup exists without a publication marker")
    old_bundle = bundle_files(b.root)
    old_register = digest(register_path)
    prior, records, splice = _records(store_id, change, root, register_path)
    if expected_splice is not None and expected_splice != splice:
        raise IncrementPublicationRefused("the splice Step Record changed after staging")
    record_digests = step_records_sha256(store_id, number, root)
    if expected_records is not None and expected_records != record_digests:
        raise IncrementPublicationRefused("an Increment Step Record changed after the Stage bound it")
    new, report, status, warnings = _check_splice(b, change, root, store, staged, register_path, records)
    staged_bundle, staged_work = prepared_paths(store_id, number, root, registry)
    check_target(staged_bundle, registry)
    check_target(staged_work, root)
    if staged_bundle.exists() or staged_work.exists():
        prepared = staged_work / "prepared.json"
        if not prepared.is_file():
            raise IncrementPublicationRefused("an unrecognised prepared Increment payload is retained for inspection")
        check_target(prepared, root)
        marker = run.read_record(prepared)
        if (
            not marker or marker.get("store_id") != store_id
            or (marker.get("increment") or {}).get("accepted_content_sha256") != accepted_digest
            or (marker.get("increment") or {}).get("splice_sha256") != digest(Path(splice["record_path"]))
            or (marker.get("increment") or {}).get("step_records_sha256") != record_digests
        ):
            raise IncrementPublicationRefused("the prepared Increment payload differs from the staged evidence")
        if staged_bundle.exists():
            verify_recovery(marker, store_id, root, registry)
            register.begin_publication(marker, root)
            return marker
        verify_work_only_orphan(marker, store_id, root, registry)
        with tempfile.TemporaryDirectory(prefix=".retired-orphan-", dir=staged_work.parent) as scratch:
            staged_work.rename(Path(scratch) / "payload")
            run.fsync_dir(staged_work.parent)
    staged_bundle.parent.mkdir(exist_ok=True)
    # Persist the .staging entry before a marker can name a bundle inside it.
    run.fsync_dir(registry)
    _probe_exchange(registry, b.root)
    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=staged_bundle.parent) as scratch:
        folded = Path(scratch) / store_id
        shutil.copytree(b.root, folded, symlinks=True)
        for relative, text in increment.fold(b, number).items():
            dest = folded / relative
            check_target(dest, folded)
            record_files.write_text(dest, text)
        # Only a not-imputed table whose last name the increment drops (#618), in the same folded copy.
        for relative in increment.fold_removals(b, number):
            dest = folded / relative
            check_target(dest, folded)
            dest.unlink()
        with tempfile.TemporaryDirectory(prefix=".prepare-", dir=staged_work.parent) as work:
            work = Path(work) / "work"
            work.mkdir()
            materialised, work_hashes = _write_prepared_work(b, folded, work, live_work)
            if not new["n_analyses"] == report["n_analyses_after"] == materialised.n_kept_rows:
                raise IncrementPublicationRefused("the staged, splice and folded Analysis counts disagree")
            marker, published = _receipt(
                b, change, root, staged, new, report, prior, records, work_hashes, status, warnings,
            )
            doc = {**change.document, "status": "published", "published": published}
            register.write_text_atomically(
                yaml.safe_dump(doc, sort_keys=False), folded / change.root.relative_to(b.root) / increment.INCREMENT_FILE,
            )
            register.write_text_atomically(marker["validation_yaml"], folded / "validation.yaml")
            folded_bundle = bundle.load(store_id, registry_root=folded)
            # ADR 0045 §2: the derived summary moves with the membership, in the same exchange.
            index.write_bundle_summary(folded_bundle)
            if errors := bundle.check(folded_bundle, previous_status=b, registry_root=registry):
                raise IncrementPublicationRefused("the staged folded Bundle is invalid:\n" + "\n".join(errors))
            if bundle_files(b.root) != old_bundle or digest(register_path) != old_register:
                raise IncrementPublicationRefused("the accepted Bundle or parent register changed during preparation")
            copy_file(register_path, work / "old" / register_path.name)
            new_bundle = bundle_files(folded)
            marker["increment"] = {
                "number": number, "accepted_content_sha256": accepted_digest,
                "staged_bundle": str(staged_bundle), "staged_work": str(staged_work),
                "archive_work": str(Path(marker["archive"]) / "work"),
                "bundle_before": old_bundle, "bundle_after": new_bundle,
                "work": work_hashes, "register_before": old_register,
                "splice_sha256": digest(Path(splice["record_path"])),
                "step_records_sha256": record_digests,
                "store_before": store_inode(store), "store_after": store_inode(staged),
            }
            run.write_record_atomically(marker, work / "prepared.json")
            _sync_tree(folded)
            _sync_tree(work)
            try:
                work.rename(staged_work)
                run.fsync_dir(staged_work.parent)
                run.fault_boundary("increment-work-prepared")
                folded.rename(staged_bundle)
                run.fsync_dir(staged_bundle.parent)
                verify_recovery(marker, store_id, root, registry)
                register.begin_publication(marker, root)
            finally:
                if not paths.publication_marker(store_id, root).exists():
                    for target in (staged_work, staged_bundle):
                        if target.exists():
                            shutil.rmtree(target)
                            run.fsync_dir(target.parent)
            return marker


def _require_held(held: dict[str, str]) -> None:
    """Refuse when a file the gate judged changed since: nothing published, the staged Increment kept."""
    changed = []
    for path, expected in sorted(held.items()):
        try:
            with Path(path).open("rb") as source:
                now = hashlib.file_digest(source, "sha256").hexdigest()
        except OSError as exc:
            now = f"unreadable ({exc.strerror or exc})"
        if now != expected:
            changed.append(f"{path} (sha256 {expected} when the gate checked it, {now} now)")
    if changed:
        raise IncrementPublicationRefused(
            "the reviewed exclusions the gate held this Increment to changed during staging: "
            + "; ".join(changed) + ". Nothing was published, and the staged Increment is kept: run the same "
            "command again, and its gate names what changed and whether the Increment must be rendered again.")


def publish_increment(
    store_id: str, number: int, *, artifact_root: Path, registry_root: Path,
    accepted_content_sha256: str, expected_splice: dict[str, Any] | None = None,
    expected_records: dict[str, str] | None = None, held: dict[str, str] | None = None,
) -> dict:
    """Verify and publish a completed Increment on explicit isolated roots.

    Recovery uses the same lock and needs only the marker and its prepared
    payload. The caller can pin the staged Step Record across the lock gap.
    `held` is what the publication gate judged the Increment by, path to
    sha256 (#647 review 2): each file is read again under the lock, before
    the marker, and a change refuses with the staged Increment kept.
    """
    paths.require_valid_store_id(store_id)
    if type(number) is not int or not 1 <= number <= 9999:
        raise IncrementPublicationRefused("the Increment number must be in 1..9999")
    root, registry = paths.staged_roots(artifact_root, registry_root)
    lock_path = paths.release_lock_path(store_id, root)
    paths.require_no_serving_aliases((paths.store_dir(store_id, root), registry / store_id, lock_path))
    check_target(lock_path, root)
    marker_path = paths.publication_marker(store_id, root)
    check_target(marker_path, root)
    locks = ReleaseLocks(root, staged=True)
    locks.acquire(store_id)
    try:
        pending = register.complete_publication(store_id, root, staged_registry=registry)
        if pending and (pending.get("increment") or {}).get("number") == number:
            if pending["increment"]["accepted_content_sha256"] != accepted_content_sha256:
                raise IncrementPublicationRefused("the recovered publication belongs to another accepted Increment digest")
            return pending
        _require_held(held or {})
        b = bundle.load(store_id, registry_root=registry)
        check_target(b.root, registry)
        _prepare_under_lock(
            b, number, root, registry, accepted_content_sha256, expected_splice, expected_records,
        )
        published = register.complete_publication(store_id, root, staged_registry=registry, by=register.BY_OWN_RUN)
        if published is None:
            raise IncrementPublicationRefused("the prepared Increment publication marker disappeared")
        return published
    finally:
        locks.release(store_id)
