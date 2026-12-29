"""Read-only command planning for the Registry's increment route, for a Hybrid or a Dense Store (ADR 0045)."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path

from ogstores import amendment, bundle, increment, paths, plan, run


@dataclass(frozen=True)
class IncrementReferences:
    """The explicit CPRA writer pins and the ordered Clumps/validation LD inputs."""

    build: dict[str, str]
    complete: dict[str, str]
    ld_argv: list[str]
    ld_inputs: list[Path]


def declared_increment_references(release: bundle.Bundle) -> IncrementReferences:
    """Reuse the phase and chromosome-specific reference contracts of the Build Recipe."""
    build = bundle.declared_reference_pins(release, "build")
    complete = bundle.declared_reference_pins(release, "complete")
    ld_argv, ld_inputs = plan.declared_ld_stores(release.build.get("post") or {})
    return IncrementReferences(build, complete, ld_argv, ld_inputs)


@dataclass(frozen=True)
class IncrementPlan:
    """Exact argv for staging and the files needed to derive the Increment's Analyses."""

    source_manifest: Path | None
    build_manifest: Path | None
    build_exclusions: Path | None
    steps: list[plan.Step]
    #: The membership change, each list apart: a replacement is never read as a drop and an
    #: unrelated add, though the splice is told to drop it (ADR 0046 §11).
    drops: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()
    readmitted: tuple[str, ...] = ()

    @property
    def splice_plan_argv(self) -> list[str]:
        return [*self.steps[-1].argv, "--plan"]


def plan_increment(
    release: bundle.Bundle, number: int, artifact_root: Path | str, *, source_format: str,
    build_workers: int | None = None,
) -> IncrementPlan:
    """Plan an accepted Increment Bundle before the route creates or executes anything.

    The caller supplies the staged Artifact Root and format read from the parent Store.
    The lifecycle must check runtime and publication preconditions before running these
    commands. The engine owns both the splice proof and the validation verdict.

    `build_workers`, given for a run, is the Increment build's `--n-workers` in place of the
    published build's. It sets how the build runs, not what it computes (the engine leaves
    `n_workers` out of a resumed build's parameter comparison), so only that value may differ,
    and `same_but_build_workers` is the comparison every check of a recorded build uses.
    """
    if build_workers is not None and (isinstance(build_workers, bool) or not isinstance(build_workers, int)
                                      or build_workers < 1):
        raise ValueError(f"build workers must be a positive whole number, not {build_workers!r}")
    if source_format not in {"0.3.0", "0.3.1", "0.4.0"}:
        raise ValueError(f"Store format {source_format} requires a compatible engine splice route")
    if release.layout == "dense" and source_format != increment.CPRA_SOURCE_RECORD_VERSION:
        raise ValueError(
            f"{release.store_id} is a Dense Store of format {source_format}; the engine splices a Dense release of "
            f"format {increment.CPRA_SOURCE_RECORD_VERSION} only (opengwasdb ADR 0125 §2)"
        )
    root = Path(artifact_root).resolve()
    # The parent's not-imputed table is held to its binding before anything else (#618).
    try:
        parent_not_imputed = bundle.bound_not_imputed(release) or {}
    except ValueError as exc:
        raise ValueError(f"{release.store_id}: {exc}") from exc
    errors = amendment.increment_changes(release, number, root)
    if errors:
        raise ValueError("\n".join(errors))

    refs = declared_increment_references(release)
    cpra = source_format == "0.4.0"
    if cpra:
        if not refs.build or not refs.complete:
            raise ValueError(f"{release.store_id} 0.4.0 splice requires the Build and Completion CPRA reference pair")
        if (release.build.get("post") or {}).get("validate", True) is not True:
            raise ValueError(f"{release.store_id} 0.4.0 splice requires post.validate")
    elif refs.build or refs.complete:
        raise ValueError(f"{release.store_id} declares CPRA inputs for a Store format {source_format} splice")
    change = increment.get(release, number)
    number_label = increment.directory_name(number)
    stem = f"increment-{number_label}"
    source_record = change.root / increment.SOURCE_RECORD_FILE
    parent = paths.store_path(release.store_id, root)
    staged = paths.partial_store_path(release.store_id, root)
    paths.require_stage_path(parent, root)

    adds = change.admits_rows
    if not adds and not change.drop_ids:
        raise ValueError(f"{release.store_id} increment {number_label} has no admitted additions or drops")
    source_manifest = build_manifest = exclusions = completed = None
    steps: list[plan.Step] = []
    destinations: list[Path] = []
    if adds:
        work = paths.work_dir(release.store_id, root) / "increments" / number_label
        stores = paths.store_dir(release.store_id, root) / "increments" / number_label
        source_manifest = change.analyses_path
        build_manifest = work / "analyses.tsv"
        exclusions = work / "analyses.exclusions.json"
        completed = stores / "completed.opengwasdb"
        destinations.extend((build_manifest, exclusions))
        # The parent's table describes the parent's Analyses. An Increment admitting none of
        # them completes without it; one admitting a name it holds is refused, never given
        # the parent's decision for an Analysis it builds anew (#618).
        # The Increment's own decisions (sidecars/not_imputed.json) are given to its completion,
        # so a name it decides itself is not the parent's to refuse (review blocker 5).
        own = increment.own_not_imputed(change)
        overlap = sorted(
            set(parent_not_imputed) - set(bundle.not_imputed_unbuilt(parent_not_imputed, change.rows()[1])) - set(own)
        )
        if replacing := [a for a in overlap if a in set(change.replaced_ids)]:
            raise ValueError(
                f"{release.store_id} increment {number_label} replaces {', '.join(replacing)}, which the parent's "
                f"{bundle.NOT_IMPUTED_SIDECAR} leaves Observed-Only; the Increment's completion is not given that "
                "decision, so the replacement would be completed where the published one was not (#618, #643)"
            )
        if overlap:
            raise ValueError(
                f"{release.store_id} increment {number_label} admits {', '.join(overlap)}, which the parent's "
                f"{bundle.NOT_IMPUTED_SIDECAR} leaves Observed-Only; an Increment is not given the parent's "
                "decisions, so it cannot be planned while it admits them (#618)"
            )
        steps.extend(_increment_steps(
            release, root, stem, build_manifest, completed, parent, source_record, cpra=cpra,
            own_not_imputed=change.root / increment.SIDECARS_DIRNAME / increment.NOT_IMPUTED_NAME if own else None,
        ))

    if build_workers is not None and steps:
        steps[0] = replace(steps[0], argv=with_build_workers(steps[0].argv, build_workers))
    records = _admission_records(release, root) if release.layout == "dense" and (
        change.drop_ids or change.replaced_ids) else []
    steps.append(_splice_step(release, change, stem, parent, staged, completed, source_record, refs, records))
    for step in steps:
        destinations.extend(step.outputs)
    for path in destinations:
        paths.require_stage_path(path, root)
        paths.require_unlinked_stage_path(path, root)
    return IncrementPlan(
        source_manifest, build_manifest, exclusions, steps,
        drops=tuple(change.drop_ids), replaced=tuple(change.replaced_ids), readmitted=tuple(change.readmitted_ids),
    )


#: The engine's worker count: how a step runs, not what it computes.
WORKERS_FLAG = f"--{plan.WORKERS_FLAG}"
#: The Increment commands whose worker count a run may give (opengwasdb-stores-643).
BUILD_COMMANDS = run.INCREMENT_COMMANDS["build"]
#: What a build's `--admission-record` directory holds its summary as (opengwasdb ADR 0072).
ADMISSION_SUMMARY = "admission.json"


def _admission_records(release: bundle.Bundle, root: Path) -> list[Path]:
    """The Admission Records of the builds that made the published Dense Store, oldest first.

    A Dense release holds only its Admission totals, so the splice takes each Analysis's counts from
    them when one leaves (opengwasdb ADR 0125 §5): the Store's own build's, beside it, then each
    published Increment's that added Analyses, kept in its `work/increments/<nnnn>/`. Refused by name
    where one is missing: the engine would refuse the counts, but could not say whose were lost.
    """
    records = [(f"{release.store_id}'s own build", paths.admission_record_path(release.store_id, root))]
    records += [
        (f"Increment {increment.directory_name(entry['increment'])}'s build",
         paths.work_dir(release.store_id, root) / "increments" / increment.directory_name(entry["increment"]) / "admission")
        for entry in amendment.live_increments(release, root) if entry.get("added") != []
    ]
    missing = [f"{whose}: {path}" for whose, path in records if not (path / ADMISSION_SUMMARY).is_file()]
    if missing:
        raise ValueError(
            f"{release.store_id}: an Analysis leaves a Dense Store only with the Admission Record of every build that "
            f"made it (opengwasdb ADR 0125 §5), and there is none for " + "; ".join(missing)
        )
    return [path for _, path in records]


def with_build_workers(argv: list[str], workers: int) -> list[str]:
    """A build's argv with `workers` as its one `--n-workers`, where the published build's stood, or appended."""
    if not set(argv[1:2]) & set(BUILD_COMMANDS):
        raise ValueError(f"only an Increment's build ({', '.join(BUILD_COMMANDS)}) takes a worker count for the run, "
                         f"not {argv[1:2]}")
    kept = _without_workers(argv)
    at = next((i for i, token in enumerate(argv) if token.partition("=")[0] == WORKERS_FLAG), None)
    if at is None:
        return [*kept, WORKERS_FLAG, str(workers)]
    before = len(_without_workers(argv[:at]))
    return [*kept[:before], WORKERS_FLAG, str(workers), *kept[before:]]


def _without_workers(argv: list[str]) -> list[str]:
    return _without_option(argv, WORKERS_FLAG)


def _without_option(argv: list[str], flag: str) -> list[str]:
    """`argv` without `flag` and its value, in either spelling (`--flag VALUE`, `--flag=VALUE`)."""
    kept: list[str] = []
    skip = False
    for token in argv:
        if skip:
            skip = False
        elif token == flag:
            skip = True
        elif not token.startswith(flag + "="):
            kept.append(token)
    return kept


def same_but_build_workers(recorded: object, planned: list[str]) -> bool:
    """Whether `recorded` is `planned`, but for an Increment build's `--n-workers`: equal for every other
    command, and equal but for that one value for a build (opengwasdb-stores-643)."""
    if not isinstance(recorded, list):
        return False
    if recorded == planned:
        return True
    if recorded[1:2] != planned[1:2] or not set(planned[1:2]) & set(BUILD_COMMANDS):
        return False
    return _without_workers(recorded) == _without_workers(planned)


def _increment_steps(
    release: bundle.Bundle, root: Path, stem: str, build_manifest: Path,
    completed: Path, parent: Path, source_record: Path, *, cpra: bool,
    own_not_imputed: Path | None = None,
) -> list[plan.Step]:
    owned = ("store-id", "release-id", "increment-of", "source-record", "admission-record", "overwrite", "resume")
    for phase in ("build", "complete"):
        options = (release.build.get(phase) or {}).get("options") or {}
        overridden = bundle.reserved_options(options, owned)
        if overridden:
            raise ValueError(f"{release.store_id} {phase}.options overrides Increment options {overridden}")

    build_options = (release.build.get("build") or {}).get("options") or {}
    if bundle.reserved_options(build_options, ("eaf-reference",)):
        raise ValueError(
            f"{release.store_id} build.options cannot set --eaf-reference for an Increment. "
            "The engine checks EAF orientation against the parent Store’s EAF Baselines."
        )

    ordinary = {step.name: step for step in plan.plan(release, root)}
    build, complete = ordinary["build"], ordinary["complete"]
    check = ordinary[plan.OBSERVED_VIEW_CHECK_STEP]
    observed = completed.with_name("observed.opengwasdb")
    admission = build_manifest.parent / "admission"
    verdict = build_manifest.parent / plan.OBSERVED_VIEW_VERDICT_FILENAME
    build_argv = [*build.argv[:2], str(build_manifest), str(observed), *build.argv[4:]]
    build_argv[build_argv.index("--release-id") + 1] = f"{release.store_id}-{stem}"
    build_argv[build_argv.index("--admission-record") + 1] = str(admission)
    build_argv.extend(("--increment-of", str(parent), "--source-record", str(source_record)))
    build_inputs = [
        build_manifest if path == paths.build_manifest_path(release.store_id, root) else path
        for path in build.inputs
    ]
    if release.layout == "dense":
        # Its axis is the parent's own, which `--increment-of` gives (opengwasdb ADR 0125 §2), so a
        # Variant Reference the parent's build took is not given again: the engine refuses both.
        own_axis = plan.path_options(build_argv, "--variant-reference")
        build_argv = _without_option(build_argv, "--variant-reference")
        build_inputs = [path for path in build_inputs if path not in own_axis]
        axis_inputs = []
    else:
        axis_inputs = [_required_path_option(build_argv, "--variant-reference"),
                       *plan.path_options(build_argv, "--reference-panel")]
    for path in axis_inputs:
        if path not in build_inputs:
            build_inputs.append(path)

    complete_argv = [*complete.argv[:2], str(observed), str(completed), *complete.argv[4:]]
    complete_argv[complete_argv.index("--release-id") + 1] = f"{release.store_id}-{stem}-completed"
    # The parent's staged not-imputed table, which the ordinary completion is given, is
    # the parent's: its caller has refused an Increment admitting any of its names (#618).
    # Only a declared table is the parent's; a recipe's explicit file is passed on as it is.
    staged_not_imputed = paths.not_imputed_path(release.store_id, root) if bundle.declares_not_imputed(release) else None
    if staged_not_imputed is not None and f"--{plan.NOT_IMPUTED_FLAG}" in complete_argv:
        at = complete_argv.index(f"--{plan.NOT_IMPUTED_FLAG}")
        if complete_argv[at + 1] == str(staged_not_imputed):
            del complete_argv[at:at + 2]
    complete_inputs = [
        observed if path == parent else path
        for path in complete.inputs
        if path != staged_not_imputed
    ]
    if own_not_imputed is not None:
        if f"--{plan.NOT_IMPUTED_FLAG}" in complete_argv:
            raise ValueError(
                f"{release.store_id} complete.options passes its own --{plan.NOT_IMPUTED_FLAG}, so the Increment's "
                f"{increment.SIDECARS_DIRNAME}/{increment.NOT_IMPUTED_NAME} cannot be given to its completion"
            )
        complete_argv.extend((f"--{plan.NOT_IMPUTED_FLAG}", str(own_not_imputed)))
        complete_inputs.append(own_not_imputed)
    ld_panel = _required_path_option(complete_argv, "--ld-panel")
    if ld_panel not in complete_inputs:  # a Hybrid's plan already names it (#627)
        complete_inputs.append(ld_panel)
    if cpra:
        complete_argv.extend(("--increment-of", str(parent)))
        complete_inputs.append(parent)
    check_argv = [*check.argv[:2], str(observed), str(completed), *check.argv[4:]]
    check_argv[check_argv.index("--output") + 1] = str(verdict)
    return [
        replace(build, name=f"{stem}-build", argv=build_argv,
                inputs=[*build_inputs, parent, source_record], outputs=[observed, admission]),
        replace(complete, name=f"{stem}-complete", argv=complete_argv,
                inputs=complete_inputs,
                outputs=[completed], published_store_arg=None),
        replace(check, name=f"{stem}-observed-view-check", argv=check_argv,
                inputs=[observed, completed], outputs=[verdict], published_store_arg=None),
    ]


def _required_path_option(argv: list[str], flag: str) -> Path:
    inputs = plan.path_options(argv, flag)
    if len(inputs) != 1:
        raise ValueError(f"{argv[1]} for an Increment needs exactly one declared {flag} path")
    return inputs[0]


def _splice_step(
    release: bundle.Bundle, change: increment.Increment, stem: str, parent: Path, staged: Path,
    completed: Path | None, source_record: Path, refs: IncrementReferences, admission_records: list[Path],
) -> plan.Step:
    attestation = json.loads(source_record.read_text(encoding="utf-8"))
    if bool(refs.build) != (attestation.get("format_version") == increment.CPRA_SOURCE_RECORD_VERSION):
        raise ValueError(f"{source_record} does not attest the splice's GWAS format")
    argv = [
        "opengwasdb", "splice-release", str(parent), str(staged),
        "--source-record", str(source_record), "--reason", change.document["reason"],
        *refs.ld_argv,
    ]
    references = list(refs.ld_inputs)
    for option, value in refs.build.items():
        argv.extend((f"--{option}", value))
        references.append(Path(value))
    inputs = [parent, source_record, *references]
    if completed is not None:
        argv.extend(("--add", str(completed)))
        inputs.append(completed)
    # A replacement is an add the splice is also told to drop (ADR 0112 §1), after the drops.
    for analysis_id in [*change.drop_ids, *change.replaced_ids]:
        if "," in analysis_id:
            raise ValueError(f"splice --drop cannot represent analysis_id {analysis_id!r}")
        argv.extend(("--drop", analysis_id))
    for record in admission_records:
        argv.extend(("--admission-record", str(record)))
        inputs.append(record)
    for name, subset in sorted(attestation["indexed_subsets"].items()):
        if not bundle.is_valid_indexed_subset_name(name):
            raise ValueError(f"invalid Indexed Variant Subset name {name!r} in {source_record}")
        path = subset["variant_list_path"]
        argv.extend(("--indexed-subset", f"{name}={path},{subset['overflow_only']}"))
        inputs.append(Path(path))
    workers = plan.declared_worker_count(release, "complete", "build")
    if workers is not None:
        argv.extend(("--n-workers", str(workers)))
    return plan.Step(f"{stem}-splice", argv, inputs, [staged], reference_inputs=tuple(references))
