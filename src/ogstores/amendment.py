"""The one amendment an accepted Release Bundle allows (ADR 0037, #305).

An accepted Release Bundle is immutable, with one exception: an Observed-Only
bundle may gain a `complete` block and switch to `completion_state:
reference_completed`, so that a Store built and published before it declared
completion can be completed later under its id. `refuse_changed_bundles`
holds such a bundle, one that completes its own Store
(`Bundle.completes_own_store`), to the Store it published, before anything is
written, and names what changed.

The baseline is the published release's records, never its Store (ADR 0023),
and only what made that Store:

- once the build phase has published (`records/register.json`), the steps
  that write its Store, `variant-reference` and `build`, must be planned as
  their records planned them (`planned_argv`, which `register` held the
  executed argv to), and the manifest the bundle's `analyses.tsv` makes now
  must be the one the Store was built from (`work/analyses.tsv`), excluding
  the same Analyses (`work/analyses.exclusions.json`, which must be present
  and readable: missing evidence is not an empty baseline);
- once the completion phase has published (`records/completion-register.json`),
  the same for its `complete`.

Post steps (`top-hits`, `rho`, `clump`, `indexed-subset-*`, `overview`, `validate`) are
re-runnable in-place additions (ADR 0034, opengwasdb ADR 0061), so a new
declaration, or a planner that has moved on since, is not a change to the
Store. Observed-only and two-id releases are not checked here, as before #305,
and `release.yaml`'s prose and provenance are left to review for every bundle.
Gaining a `complete` block passes: the build phase plans what the bundle
planned as `observed_only` (`plan._plan_completing_own_store`).

A record names the artifact root it was written under (`record_path`), and the
bundle is planned under that root for the comparison, so a release copied to
another root still matches. `--config force=1` keeps its meaning: a forced run
may rebuild from a changed bundle, so a forced release is not checked.

One documented exception qualifies ADR 0037's exact-argv rule (#341). A Store
published before this repository passed `--association-coverage` to its Ragged
builders has a `build` record that names no coverage, while the plan now names
the release's declared one. Read as a change, that would refuse the completion
#224 wants for such a Store -- for a reason that is not a rebuild: the flag
names what the old builder hard-coded, the Store's data does not change, and
the owner's pre-release decision on opengwas/opengwasdb#298 applies such
metadata changes in place (#359 relabels the manifests). So a recorded argv
that names no coverage matches a planned argv that differs by exactly the
declaration-derived `--association-coverage <release.yaml value>` pair
(`_legacy_coverage_amendment`). Nothing else is tolerated: a recorded argv that
*does* name a coverage -- another value included -- is compared whole, as is
every other token. The exception is one-directional by construction: a record
that predates the flag cannot witness the value it was built at, so the
completion's own report is what holds the release to its declaration, and
`register` refuses a mismatch (#341).

A second exception follows the same rule (#428, ADR 0037 amended). Every
builder has required `--admission-record` since opengwasdb 0.5.0, so `plan()`
composes `--admission-record <artifact-root>/<id>/store.opengwasdb.admission`
on every build step, and a Store published before #428 has a `build` record
that names none. The flag says where the builder writes a side record, outside
the Store; it changes no Store data. So a recorded argv equal to the plan
without that composed pair, at the record's own root, matches
(`_legacy_admission_record_amendment`). For a Ragged record that predates #341
too, the plan may also differ by the coverage pair. A record that names an
Admission record, at any path, is compared whole. `register`'s drift check
tolerates the same pair (`plan.planned_before_admission_record`).

A third follows from ADR 0045 §§1, 5 and 7 (#618). An accepted Increment drop of
the last Analysis a bundle's generated not-imputed table names removes the table
and its binding, so the plan stops composing `--not-imputed`. The original
`complete` record, which stays the Store's data lineage, still names the staged
copy. The publication that made the change recorded it
(`increment.not_imputed_change`), in the Increment's `published` block and the
register record's `increments` entry. While that lineage is live, the record may
differ from the plan by exactly that pair at the record's own root
(`_not_imputed_removal`), and the bundle must declare the binding the lineage
left (`_not_imputed_lineage_changes`). Without such evidence, every difference is
compared whole, as before. `register`'s drift check is unchanged. A gated
completion's own evidence names the table it read: before any change is
recorded, the bundle must still bind that digest, so a table regenerated under
the same path is refused before a drop can publish from it
(`_producer_read_other_table`).

A fourth follows from completing a published release again (ADR 0037,
amendment for stores#665). The new release keeps the build whose observed associations it
holds, so its `build` record names the `--release-id` that build ran with,
while the plan names the recipe's new `release_revision`. The completion
register record's `recompletion` block names both, and the record may differ
from the plan by exactly that value (`_renamed_build`).
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ogstores import bundle as bundle_module
from ogstores import correction_review
from ogstores import increment as increment_module
from ogstores import manifest, paths, record_files, resources, run
from ogstores.bundle import Bundle
from ogstores.plan import (
    ASSOCIATION_COVERAGE_FLAG,
    BUILD_PHASE,
    COMPLETION_PHASE,
    NOT_IMPUTED_FLAG,
    REGISTER_STEPS,
    Step,
    plan,
    planned_before_admission_record,
)

# The steps whose argv made a published Store; every other step is a
# re-runnable in-place addition to it.
STORE_WRITING_STEPS: frozenset[str] = run.STORE_PRODUCING_STEPS | {run.VARIANT_REFERENCE_STEP}

#: The validator rule a `--convert-legacy` rewrite records when it leaves indels spelt sorted.
INDEL_ORDER_RULE: str = "variant_table.indel_order"

#: The flag #341 added to every Ragged build step, in both renderings a recipe
#: or a plan may use (`--flag value` and `--flag=value`).
COVERAGE_FLAG: str = f"--{ASSOCIATION_COVERAGE_FLAG}"


#: The flag a completion is given a bundle's generated not-imputed table by (#618).
NOT_IMPUTED_OPTION: str = f"--{NOT_IMPUTED_FLAG}"


class AmendmentError(RuntimeError):
    """A bundle that completes its own Store no longer plans the Store it published."""


def _read_record(path: Path) -> dict[str, Any] | None:
    """A step record, None only when there is no such file; a ValueError, naming it, if it cannot be read.

    A record that exists but is not a readable JSON object is not a missing
    one: read as missing, a register record would make its published phase
    look unpublished and leave it unchecked (#305), as `register.forced_completion`
    refuses to read it as unforced (#309). `run.read_record` is the reader.
    """
    return run.read_record(path)


def _record_root(record: dict[str, Any], store_id: str, default: Path) -> Path:
    """The artifact root a record was written under, from its own `record_path`."""
    record_path = Path(str(record.get("record_path") or ""))
    if record_path.parent.name == "records" and record_path.parent.parent.name == store_id:
        return record_path.parents[2]
    return default


def _names_coverage(argv: list[str]) -> bool:
    """Whether `argv` says anything about Association Coverage, in either spelling."""
    return any(token == COVERAGE_FLAG or token.startswith(f"{COVERAGE_FLAG}=") for token in argv)


def _legacy_coverage_amendment(planned: list[str], recorded: list[str], b: Bundle) -> bool:
    """Whether `recorded` is `planned` without the coverage pair #341 composed (ADR 0040).

    True only when the plan names exactly one declaration-derived
    `--association-coverage <release.yaml value>` pair, the recorded argv names
    no coverage at all, and the two are otherwise identical. A record that
    names a coverage is never tolerated, whatever it says, and neither is any
    other difference: this is the one compatibility exception ADR 0040 records,
    not a general tolerance for a changed plan.
    """
    positions = [index for index, token in enumerate(planned) if token == COVERAGE_FLAG]
    if len(positions) != 1:
        return False
    index = positions[0]
    if len(planned) < index + 2:
        return False
    try:
        declared = b.association_coverage
    except ValueError:
        # No checkable declaration, so no pair the exception could derive.
        return False
    if planned[index + 1] != declared:
        return False
    if _names_coverage(recorded):
        return False
    return recorded == [*planned[:index], *planned[index + 2:]]


def _legacy_admission_record_amendment(
    planned: list[str], recorded: list[str], b: Bundle, record_root: Path
) -> bool:
    """Whether `recorded` is `planned` as planned before #428 (ADR 0037, amended).

    True only when the plan names exactly the composed `--admission-record`
    pair for the record's own root, and the record is the plan without it, or
    also without #341's coverage pair, for a Ragged record that predates both.
    A record that names an Admission record, anywhere, is compared whole.
    """
    before = planned_before_admission_record(planned, b.store_id, record_root)
    if before is None:
        return False
    return recorded == before or _legacy_coverage_amendment(before, recorded, b)


def _registered_inputs(register: dict[str, Any]) -> list[Path]:
    """The records a published phase's register record registered (`inputs`), parsed once."""
    return [Path(str(p)) for p in register.get("inputs") or []]


def _is_rewrite_record_of(path: Path, store_id: str) -> bool:
    """Whether `path` is `<root>/<store_id>/records/rewrite-release.json` under any artifact root."""
    return (
        path.name == f"{run.REWRITE_RELEASE_STEP}.json"
        and path.parent.name == "records"
        and path.parent.parent.name == store_id
    )


def _rewrite_changes(b: Bundle, phase: str, register: dict[str, Any], inputs: list[Path], root: Path) -> list[str]:
    """Whether a published phase's rewrite is the record `publish_rewrite` left, and names this Store (#527).

    A release `publish_rewrite` published (ADR 0043) keeps the replaced
    release's `inputs` and adds `records/rewrite-release.json`, and writes a
    `rewrite` block naming it (`rewrite.record`). The Store-writing steps are
    still compared to the records of the release the conversion converted
    (`_phase_changes`): that release's `build` record is the Store's data
    lineage, and the rewrite is not a build. What the rewrite adds is held
    here. A register record with neither marker is not a rewritten release and
    is not asked for one. With either, both must identify this Store's own
    `rewrite-release` record (a relocated artifact root is allowed), no input
    may be another Store's rewrite record or one under another filename, and
    that record must exist, be readable, and name this Store.
    """
    store_id = b.store_id
    stems = [p for p in inputs if p.stem == run.REWRITE_RELEASE_STEP]
    if not stems and "rewrite" not in register:
        return []
    path = paths.record_path(store_id, run.REWRITE_RELEASE_STEP, root=root)
    changes: list[str] = []
    own = [p for p in stems if _is_rewrite_record_of(p, store_id)]
    for other in stems:
        if other not in own:
            changes.append(f"{store_id}: {phase} phase lists {other}, which is not {store_id}'s {path.name}")
    if not own:
        changes.append(f"{store_id}: {phase} phase records a rewrite, but its inputs do not list {path.name}")
    block = register.get("rewrite")
    if not isinstance(block, dict):
        changes.append(f"{store_id}: {phase} phase lists {path.name}, but records no `rewrite` block ({block!r})")
    elif not isinstance(block.get("record"), str) or not _is_rewrite_record_of(Path(block["record"]), store_id):
        changes.append(
            f"{store_id}: {phase} phase `rewrite.record` {block.get('record')!r} is not {store_id}'s {path.name}"
        )
    if changes:
        return changes
    try:
        record = _read_record(path)
    except ValueError as exc:
        return [f"{store_id}: {phase} phase rewrite cannot be compared: {exc}"]
    if record is None:
        return [f"{store_id}: {phase} phase was published from a rewritten release, but there is no record at {path}"]
    if record.get("step") != run.REWRITE_RELEASE_STEP or record.get("store_id") != store_id:
        return [
            f"{store_id}: {phase} phase rewrite record {path} is for step {record.get('step')!r} of "
            f"{record.get('store_id')!r}, not {run.REWRITE_RELEASE_STEP!r} of {store_id}"
        ]
    return []


def _indel_order_changes(b: Bundle, register: dict[str, Any]) -> list[str]:
    """Refuse completing a converted Store whose rewrite recorded `variant_table.indel_order` (#527, ADR 0037 amended).

    The rewrite's deviations are in the register record `publish_rewrite`
    wrote (`rewrite.deviations`), never the Store's manifest (ADR 0023). A
    Store that spells some indels sorted would gain panel indels spelt
    reference first beside them, and a deletion could appear under two ALIDs;
    the engine does not refuse it, so this does, before anything is written.
    """
    block = register.get("rewrite")
    deviations = block.get("deviations") if isinstance(block, dict) else None
    if isinstance(deviations, list) and INDEL_ORDER_RULE in deviations:
        return [
            f"{b.store_id}: its published release is a conversion that records `{INDEL_ORDER_RULE}`, so its "
            "indels may be spelt sorted and completing it can duplicate deletions; the owner ruled (25 Nov "
            "2026) that it is completed only after a rebuild from source"
        ]
    return []


@dataclass(frozen=True)
class _NotImputedLineage:
    """What the live lineage's publications say of the generated not-imputed declaration (#618).

    `original` is the binding the first recorded change replaced, the
    declaration the original completion was given, None when that change
    added the first one (an Increment's first Observed-Only Analysis); `active` the binding the
    last one left, None once its last name was dropped; `by` that increment.
    """

    original: str | None
    active: str | None
    by: str


def _not_imputed_lineage(b: Bundle, register: dict[str, Any]) -> tuple[_NotImputedLineage | None, list[str]]:
    """The live lineage's record of changes to the generated not-imputed declaration, and why it cannot be read (#618).

    The lineage is the register record's `increments` list (ADR 0045 §5). An
    entry carries `not_imputed` only when its publication's fold changed the
    declaration (`increment.not_imputed_change`), and its Increment Bundle's
    `published` block must carry the same evidence, naming only Analyses that
    increment drops. Each change must start from the binding the last one
    left, so the chain runs from the original declaration to the active one.
    Entries without evidence, an unrelated Increment's or one published
    before #618, change nothing. No `increments` list, as a forced rebuild
    leaves (ADR 0045 §1), is no lineage: None.
    """
    entries = (register or {}).get("increments")
    if not isinstance(entries, list) or not entries:
        return None, []
    store_id = b.store_id
    key = increment_module.NOT_IMPUTED_EVIDENCE_KEY
    where = f"{store_id}: completion phase: the not-imputed lineage cannot be compared"
    increments, problems = increment_module.scan(b)
    if problems:
        return None, [f"{where}: {problem}" for problem in problems]
    published = {inc.number: inc for inc in increments if inc.status == "published"}
    lineage: _NotImputedLineage | None = None
    changes: list[str] = []
    for entry in entries:
        recorded = entry.get(key) if isinstance(entry, dict) else None
        number = entry.get("increment") if isinstance(entry, dict) else None
        inc = published.get(number) if type(number) is int else None
        declared = (inc.document.get("published") or {}).get(key) if inc is not None else None
        if recorded is None and declared is None:
            continue
        if inc is None:
            changes.append(f"{where}: the register record's increment {number!r} records `{key}`, but no "
                           "published Increment Bundle has that number")
            continue
        name = increment_module.directory_name(inc.number)
        if recorded != declared:
            changes.append(f"{where}: increment {name} recorded `{key}` {declared!r} in its declaration but "
                           f"{recorded!r} in the register record")
            continue
        if invalid := increment_module.not_imputed_evidence_errors(recorded, inc.drop_ids):
            changes += [f"{where}: increment {name}'s `{key}` {problem}" for problem in invalid]
            continue
        if lineage is not None and recorded["sha256_before"] != lineage.active:
            changes.append(
                f"{where}: increment {name} changed the not-imputed declaration from {recorded['sha256_before']}, "
                f"but increment {lineage.by} left it at {lineage.active or 'none'}"
            )
            continue
        lineage = _NotImputedLineage(
            original=lineage.original if lineage is not None else recorded["sha256_before"],
            active=recorded["sha256_after"], by=name,
        )
    return (None if changes else lineage), changes


def _not_imputed_lineage_changes(b: Bundle, lineage: _NotImputedLineage) -> list[str]:
    """The bundle must declare the not-imputed table its live lineage left, and nothing else (#618).

    A table restored, rebound to other bytes under the same filename, or
    removed with no publication recording it, is a recipe change the lineage
    does not explain.
    """
    try:
        bound = bundle_module.not_imputed_binding(b.build)
    except ValueError as exc:
        return [f"{b.store_id}: completion phase: {exc}"]
    if bound == lineage.active and (lineage.active is not None or not bundle_module.declares_not_imputed(b)):
        return []
    return [
        f"{b.store_id}: completion phase: build.yaml binds {bundle_module.NOT_IMPUTED_SIDECAR} to "
        f"{bound or 'nothing'}, but increment {lineage.by}'s publication left "
        f"{lineage.active or 'no table'}; {INCREMENT_POINTER}"
    ]


def _producer_read_other_table(
    b: Bundle, record: dict[str, Any], record_root: Path, lineage: _NotImputedLineage | None,
) -> str | None:
    """Why a completion record's own evidence contradicts the declaration it should have read, or None (#618).

    A gated completion's evidence names the content of each input it read
    (`release_identity.input_evidence`). When it names the staged table, that
    digest is the original declaration. Before the live lineage records any
    change, the bundle must still bind it: a table regenerated under the same
    path leaves the argv as it was, so only this names it. Once a change is
    recorded, the first change must have replaced it, and the chain holds the
    binding from there. A record without such evidence, or a bundle that
    declares no table and has no lineage (a recipe's own file, held by the
    sequence evidence), says nothing here.
    """
    evidence = record.get("evidence")
    inputs = evidence.get("inputs") if isinstance(evidence, dict) else None
    if not isinstance(inputs, list):
        return None
    table = str(paths.not_imputed_path(b.store_id, root=record_root))
    read_items = [item for item in inputs if isinstance(item, dict) and item.get("path") == table]
    if not read_items:
        return None
    digest = read_items[0].get("digest")
    read = digest.get("sha256") if isinstance(digest, dict) else None
    if lineage is not None:
        if read == lineage.original:
            return None
        return (
            f"{b.store_id}: completion phase: the completion read {table} with sha256 {read!r}, but the "
            f"lineage's first change to the not-imputed declaration replaced {lineage.original}"
        )
    try:
        bound = bundle_module.not_imputed_binding(b.build)
    except ValueError as exc:
        return f"{b.store_id}: completion phase: {exc}"
    if bound is None or read == bound:
        return None
    return (
        f"{b.store_id}: completion phase: the completion read {table} with sha256 {read!r}, but build.yaml "
        f"binds {bound}: the not-imputed declaration changed since the Store was made, and no publication "
        f"records the change; {INCREMENT_POINTER}"
    )


def _names_not_imputed(argv: list[str]) -> bool:
    """Whether `argv` gives a completion a not-imputed table, in either spelling."""
    return any(token == NOT_IMPUTED_OPTION or token.startswith(f"{NOT_IMPUTED_OPTION}=") for token in argv)


def _not_imputed_removal(
    planned: list[str], recorded: list[str], b: Bundle, record_root: Path, lineage: _NotImputedLineage | None,
) -> bool:
    """Whether `recorded` is `planned` with the generated table the live lineage removed (#618).

    True only when the live lineage records the drop of the table's last name
    (`active` is None), the bundle declares no table and the plan names no
    `--not-imputed`, and the recorded argv names it exactly once, as the
    staged copy at the record's own root, and is otherwise the plan. Every
    other difference, an explicit file at that path included, is compared
    whole.
    """
    if lineage is None or lineage.active is not None or bundle_module.declares_not_imputed(b):
        return False
    if _names_not_imputed(planned):
        return False
    named = [i for i, token in enumerate(recorded) if token.startswith(NOT_IMPUTED_OPTION)]
    if len(named) != 1 or recorded[named[0]] != NOT_IMPUTED_OPTION or named[0] + 1 >= len(recorded):
        return False
    at = named[0]
    if recorded[at + 1] != str(paths.not_imputed_path(b.store_id, root=record_root)):
        return False
    return [*recorded[:at], *recorded[at + 2:]] == planned


def _not_imputed_addition(
    planned: list[str], recorded: list[str], b: Bundle, record_root: Path, lineage: _NotImputedLineage | None,
) -> bool:
    """Whether `planned` is `recorded` with the generated table the live lineage added (#643).

    The mirror of :func:`_not_imputed_removal`. True only when the live lineage's first
    change added the table to a Store that had none (`original` is None) and left one
    (`active`), the bundle declares it, the recorded argv names no `--not-imputed`, and
    the plan names it exactly once, as the staged copy at the record's own root, and is
    otherwise the record. Every other difference is compared whole.
    """
    if lineage is None or lineage.original is not None or lineage.active is None:
        return False
    if not bundle_module.declares_not_imputed(b) or _names_not_imputed(recorded):
        return False
    named = [i for i, token in enumerate(planned) if token.startswith(NOT_IMPUTED_OPTION)]
    if len(named) != 1 or planned[named[0]] != NOT_IMPUTED_OPTION or named[0] + 1 >= len(planned):
        return False
    at = named[0]
    if planned[at + 1] != str(paths.not_imputed_path(b.store_id, root=record_root)):
        return False
    return [*planned[:at], *planned[at + 2:]] == recorded


#: The completion register record's block for a release completed again (`ogstores.recomplete`).
RECOMPLETION_BLOCK: str = "recompletion"
#: Its key that says the observed data was built again from the study files, not extracted.
REBUILT_FROM_SOURCE: str = "rebuilt_from_source"
#: Its key that gives, for each release built again from source, how many Increments were published by then: all in
#: its rows. No Increment names such a release, and a later correction is placed by it (`correction_placements`).
REBUILT_RELEASES: str = "rebuilt_releases"
_RELEASE_ID_FLAG = "--release-id"


def _renamed_build(planned: list[str], recorded: list[str], renamed: tuple[str, str] | None) -> bool:
    """Whether `planned` is `recorded` with its one `--release-id` value moved as `renamed` (old, new) says."""
    if renamed is None or recorded.count(_RELEASE_ID_FLAG) != 1 or planned.count(_RELEASE_ID_FLAG) != 1:
        return False
    at = recorded.index(_RELEASE_ID_FLAG) + 1
    if recorded[at:at + 1] != [renamed[0]]:
        return False
    return planned == [*recorded[:at], renamed[1], *recorded[at + 1:]]


def recorded_build_release_id(b: Bundle, root: Path) -> str | None:
    """The one `--release-id` the published `build` record planned, or None when it names no one id."""
    record = _read_record(paths.record_path(b.store_id, "build", root=root))
    argv = (record or {}).get("planned_argv")
    if not isinstance(argv, list) or argv.count(_RELEASE_ID_FLAG) != 1:
        return None
    value = argv[argv.index(_RELEASE_ID_FLAG) + 1:][:1]
    return str(value[0]) if value else None


def _published_rename(b: Bundle, root: Path) -> tuple[str, str] | None:
    """The (old, new) build release ids the published release's `recompletion` block records, or None."""
    register = _read_record(paths.record_path(b.store_id, REGISTER_STEPS[COMPLETION_PHASE], root=root))
    block = (register or {}).get(RECOMPLETION_BLOCK)
    if not isinstance(block, Mapping):
        return None
    old, new = block.get("build_release_id"), block.get("observed_release_id")
    return (old, new) if isinstance(old, str) and isinstance(new, str) else None


def observed_data_changes(b: Bundle, artifact_root: Path | str, observed_release_id: str) -> list[str]:
    """How the bundle no longer describes the observed data its published release holds.

    The build phase's Store-writing steps and membership against their records,
    as `published_store_changes` compares them, but for the build's
    `--release-id`, which a release completed again takes anew. Its completion
    is not compared: another completion is what the caller is about to run.
    """
    root = Path(artifact_root)
    register = _read_record(paths.record_path(b.store_id, REGISTER_STEPS[BUILD_PHASE], root=root))
    if register is None:
        return [f"{b.store_id}: its build phase has no register record"]
    inputs = _registered_inputs(register)
    built_as = recorded_build_release_id(b, root)
    renamed = (built_as, observed_release_id) if built_as is not None else None
    return [
        *_rewrite_changes(b, BUILD_PHASE, register, inputs, root),
        *_phase_changes(b, BUILD_PHASE, register, inputs, root, renamed=renamed),
        *_membership_changes(b, root),
    ]


def _phase_changes(
    b: Bundle, phase: str, register: dict[str, Any], inputs: list[Path], root: Path,
    *, renamed: tuple[str, str] | None = None,
) -> list[str]:
    """How the bundle's plan of one published phase's Store-writing steps differs from their records.

    `renamed` is the build's (old, new) `--release-id` when the release was completed again.
    """
    store_id = b.store_id
    plans: dict[Path, dict[str, Step]] = {}

    def planned_at(record_root: Path) -> dict[str, Step]:
        if record_root not in plans:
            plans[record_root] = {step.name: step for step in plan(b, artifact_root=record_root) if step.phase == phase}
        return plans[record_root]

    phase_plan = planned_at(_record_root(register, store_id, root))
    if not phase_plan:
        return [f"{store_id}: its {phase} phase is published, but the bundle no longer plans one"]
    lineage, changes = (
        _not_imputed_lineage(b, register) if phase == COMPLETION_PHASE and register.get("success") is True
        else (None, [])
    )
    if lineage is not None:
        changes += _not_imputed_lineage_changes(b, lineage)
    planned = [name for name in phase_plan if name in STORE_WRITING_STEPS]
    registered = [p.stem for p in inputs]
    if corrected_by(register, inputs):
        # An accepted same-ID correction published this phase's Store (ADR 0045, 17 Dec 2026, #619): its
        # review stands where the producing step would, bound by the acceptance, not by an argv. The
        # planned producer has no record to compare; the recipe's other Store-writing steps still do.
        planned = [name for name in planned if name not in run.STORE_PRODUCING_STEPS]
    registered = [name for name in registered if name in STORE_WRITING_STEPS]
    changes += [
        f"{store_id}: {phase} phase step {name!r} is planned, but its published release has no such step"
        for name in planned
        if name not in registered
    ]
    changes += [
        f"{store_id}: {phase} phase step {name!r} was published, but the bundle no longer plans it"
        for name in registered
        if name not in planned
    ]
    for name in (n for n in registered if n in planned):
        try:
            record = _read_record(paths.record_path(store_id, name, root=root))
        except ValueError as exc:
            changes.append(f"{store_id}: {phase} phase step {name!r} cannot be compared: {exc}")
            continue
        if record is None or not isinstance(record.get("planned_argv"), list):
            changes.append(f"{store_id}: {phase} phase step {name!r} has no record of the argv it planned")
            continue
        record_root = _record_root(record, store_id, root)
        step = planned_at(record_root).get(name)
        if phase == COMPLETION_PHASE and (read_other := _producer_read_other_table(b, record, record_root, lineage)):
            changes.append(read_other)
        if lineage is not None and lineage.active is None and step is not None and _names_not_imputed(step.argv):
            # Whatever its path: the lineage removed the generated table, and a table the
            # recipe names now is another decision, not the one the record names (#618).
            changes.append(
                f"{store_id}: {phase} phase step {name!r} names {NOT_IMPUTED_OPTION}, but increment "
                f"{lineage.by}'s publication removed the generated {bundle_module.NOT_IMPUTED_SIDECAR}; "
                f"{INCREMENT_POINTER}"
            )
            continue
        if step is None or step.argv == record["planned_argv"]:
            continue
        if _not_imputed_removal(step.argv, record["planned_argv"], b, record_root, lineage):
            # The live lineage's publication recorded the drop of the generated
            # table's last name; the original record still names it (#618).
            continue
        if _not_imputed_addition(step.argv, record["planned_argv"], b, record_root, lineage):
            # The live lineage's publication added the first Observed-Only Analysis;
            # the original record names no table (#643).
            continue
        if _legacy_coverage_amendment(step.argv, record["planned_argv"], b):
            # Published before #341: its record names no coverage and the plan
            # differs by the declared flag alone (ADR 0040).
            continue
        if _legacy_admission_record_amendment(step.argv, record["planned_argv"], b, record_root):
            # Published before #428: its record names no Admission record and
            # the plan differs by the composed pair, and maybe #341's, alone.
            continue
        if phase == BUILD_PHASE and _renamed_build(step.argv, record["planned_argv"], renamed):
            # Completed again from its own observed data: the build is the one it always had.
            continue
        changes.append(
            f"{store_id}: {phase} phase step {name!r}: {run.argv_change(record['planned_argv'], step.argv)}"
        )
    return changes


#: The step record a published same-ID correction leaves (`ogstores.publish_correction.CORRECTION_STEP`).
CORRECTION_STEP: str = "correction"


def corrected_by(register: Mapping[str, Any], inputs: list[Path]) -> bool:
    """Whether a successful register record published a correction: its block names it, and it registered the review."""
    block = register.get("correction")
    return (register.get("success") is True and isinstance(block, Mapping) and block.get("producer") == CORRECTION_STEP
            and CORRECTION_STEP in {p.stem for p in inputs})


def _manifest_rows(path: Path) -> tuple[list[str], dict[str, dict[str, str]]]:
    with open(path, encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        rows = {row[manifest.ANALYSIS_ID_COLUMN]: row for row in reader}
        return list(reader.fieldnames or []), rows


def _excluded(sidecar: Path) -> set[str]:
    """The Analyses an exclusion audit sidecar drops; see `_exclusion_reasons`."""
    return set(_exclusion_reasons(sidecar))


def _exclusion_reasons(sidecar: Path) -> dict[str, str]:
    """The Analyses an exclusion audit sidecar drops; a ValueError, naming it, if it cannot say.

    A missing or unreadable sidecar is not "no exclusions": read as that, the
    published Store's excluded Analyses would go unchecked (#305).
    """
    try:
        document = json.loads(sidecar.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"no exclusion audit sidecar at {sidecar}") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"the exclusion audit sidecar {sidecar} cannot be read: {exc}") from exc
    dropped = document.get("dropped") if isinstance(document, dict) else None
    if not isinstance(dropped, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("analysis_id"), str) for entry in dropped
    ):
        raise ValueError(f"the exclusion audit sidecar {sidecar} does not list its dropped Analyses by `analysis_id`")
    return {entry["analysis_id"]: str(entry.get("inclusion_reason") or "") for entry in dropped}


#: What every membership refusal says a change under the same id must be (ADR 0045).
INCREMENT_POINTER: str = (
    "a membership change under this Store id is an accepted Increment Bundle (ADR 0045), "
    "and `--config force=1` rebuilds from the bundle as it stands"
)


def _publishing_register(b: Bundle, root: Path) -> dict[str, Any] | None:
    """The register record of the release's last published phase, or None when none has published."""
    latest = None
    for register_step in REGISTER_STEPS.values():
        record = _read_record(paths.record_path(b.store_id, register_step, root=root))
        if record is not None:
            latest = record
    return latest


def live_increments(b: Bundle, artifact_root: Path | str) -> list[dict[str, Any]]:
    """The published release's own increments, oldest first: its register record's `increments` (ADR 0045 §5).

    A forced rebuild writes a record without the list, so the increments published before it, which
    the rebuild folded in, are not among them.
    """
    entries = (_publishing_register(b, Path(artifact_root)) or {}).get("increments") or []
    if not isinstance(entries, list) or not all(isinstance(e, dict) and type(e.get("increment")) is int for e in entries):
        raise ValueError(f"{b.store_id}: the published release's register record lists malformed increments")
    return entries


def _recorded_work_files(
    b: Bundle, root: Path, manifest_p: Path, sidecar_p: Path, *, register: dict[str, Any] | None = None,
) -> list[str]:
    """The `work/` files must be the ones the last increment publication recorded (ADR 0045 §5).

    The increment route rewrites both files at publication and records their
    sha256 in the Increment Bundle's `published` block and in the register
    record's `increments` list. The lineage is live while the published
    phase's register record carries that list: a forced rebuild writes a
    register record without one, and the baseline starts again from it
    (ADR 0045 §1). An increments directory that cannot be read refuses: an
    unreadable declaration is never an absent one.
    """
    increments, problems = increment_module.scan(b)
    if problems:
        return [f"{b.store_id}: membership cannot be compared: {problem}" for problem in problems]
    try:
        if register is None:
            register = _publishing_register(b, root)
    except ValueError as exc:
        return [f"{b.store_id}: membership cannot be compared: {exc}"]
    entries = (register or {}).get("increments")
    correction = (register or {}).get("correction")
    # A correction wrote the files last when no Increment was published after it. An effect-scale
    # correction carries the `increments` list forward and records its length (`after_increments`).
    latest = isinstance(correction, Mapping) and (
        not entries or (isinstance(entries, list) and correction.get("after_increments") == len(entries)))
    if latest and isinstance(correction, Mapping) and correction.get("producer") == CORRECTION_STEP:
        # A correction rewrote both files inside its publication and recorded them (#619).
        found: list[str] = []
        for path, key in ((manifest_p, "manifest_sha256"), (sidecar_p, "exclusions_sha256")):
            actual = resources.sha256_file(path) if path.is_file() else None
            if actual != correction.get(key):
                found.append(f"{b.store_id}: membership: {path} is not the file the correction's publication "
                             f"recorded (sha256 {actual}, recorded {correction.get(key)!r}): no publication wrote it")
        return found
    if not entries:
        return []
    entry = entries[-1] if isinstance(entries, list) and isinstance(entries[-1], dict) else {}
    published = [inc for inc in increments if inc.status == "published"]
    if not published or entry.get("increment") != published[-1].number:
        return [
            f"{b.store_id}: membership: the register record's last increment is {entry.get('increment')!r}, "
            f"but the last published Increment Bundle is "
            f"{increment_module.directory_name(published[-1].number) if published else 'none'}"
        ]
    last = published[-1]
    block = last.document.get("published") or {}
    name = increment_module.directory_name(last.number)
    changes: list[str] = []
    for path, key in ((manifest_p, "manifest_sha256"), (sidecar_p, "exclusions_sha256")):
        if block.get(key) != entry.get(key):
            changes.append(
                f"{b.store_id}: membership: increment {name} recorded {key} {block.get(key)!r} in its "
                f"declaration but {entry.get(key)!r} in the register record"
            )
            continue
        if not path.is_file():
            continue
        actual = resources.sha256_file(path)
        if actual != entry.get(key):
            changes.append(
                f"{b.store_id}: membership: {path} is not the file increment {name} recorded "
                f"(sha256 {actual}, recorded {entry.get(key)!r}): no publication wrote it"
            )
    return changes


def increment_work_current(b: Bundle, artifact_root: Path | str) -> bool:
    """Whether committed Increment evidence accounts for both current build work files."""
    root = Path(artifact_root)
    if os.path.lexists(paths.publication_marker(b.store_id, root)):
        return False
    manifest_p = paths.build_manifest_path(b.store_id, root)
    sidecar_p = paths.build_manifest_sidecar_path(b.store_id, root)
    if not all(p.is_file() and not p.is_symlink() for p in (manifest_p, sidecar_p)):
        return False
    try:
        recorded = _publishing_register(b, root)
        if not recorded or recorded.get("success") is not True:
            return False
        corrected = corrected_by(recorded, [Path(str(i)) for i in recorded.get("inputs") or []])
        if not (recorded.get("increments") or corrected):
            return False
        return not _recorded_work_files(b, root, manifest_p, sidecar_p, register=recorded)
    except (OSError, ValueError):
        return False


def correction_current(b: Bundle, artifact_root: Path | str) -> bool:
    """Whether an accepted same-ID correction published the release's completion phase, as its records say (#619).

    The correction stands as the phase's producer (ADR 0045, 17 Dec 2026): its
    completion register record names it (`corrected_by`), its `correction`
    step record is beside it, nothing is pending, and the `work/` files are the
    ones it recorded. The workflow then schedules nothing of the phase on its
    account (`workflow/Snakefile`, `last_step_record`); a forced run rebuilds
    it as before.
    """
    root = Path(artifact_root)
    if os.path.lexists(paths.publication_marker(b.store_id, root)):
        return False
    try:
        recorded = _read_record(paths.record_path(b.store_id, REGISTER_STEPS[COMPLETION_PHASE], root=root))
    except ValueError:
        return False
    if not recorded or not corrected_by(recorded, [Path(str(i)) for i in recorded.get("inputs") or []]):
        return False
    if not paths.record_path(b.store_id, CORRECTION_STEP, root=root).is_file():
        return False
    return increment_work_current(b, root)


def membership_changes(b: Bundle, artifact_root: Path | str) -> list[str]:
    """How the bundle's membership differs from its published Store's, the `work/` files (ADR 0025, ADR 0045).

    Empty when the bundle materialises to exactly the published build manifest
    and excluded Analyses, and, once an increment has published, when those
    files are the ones it recorded. An open Increment Bundle touches neither.
    """
    return _membership_changes(b, Path(artifact_root))


def _membership_changes(b: Bundle, root: Path) -> list[str]:
    """How the build manifest the bundle makes now differs from the one its Store was built from."""
    store_id = b.store_id
    published = paths.build_manifest_path(store_id, root=root)
    published_sidecar = paths.build_manifest_sidecar_path(store_id, root=root)
    if not published.is_file():
        return [f"{store_id}: membership cannot be compared: no derived build manifest at {published}"]
    recorded = _recorded_work_files(b, root, published, published_sidecar)
    try:
        reasons_then = _exclusion_reasons(published_sidecar)
    except ValueError as exc:
        return [f"{store_id}: membership cannot be compared: {exc}"]
    excluded_then = set(reasons_then)
    with tempfile.TemporaryDirectory() as scratch:
        current, current_sidecar = Path(scratch) / "analyses.tsv", Path(scratch) / "exclusions.json"
        try:
            manifest.materialise_build_manifest(b.analyses_path, current, current_sidecar)
        except manifest.ManifestError as exc:
            return [f"{store_id}: membership: {b.analyses_path} no longer makes a build manifest: {exc}"]
        reasons_now = _exclusion_reasons(current_sidecar)
        excluded_now = set(reasons_now)
        if current.read_bytes() == published.read_bytes() and reasons_now == reasons_then:
            return recorded
        current_columns, current_rows = _manifest_rows(current)
        published_columns, published_rows = _manifest_rows(published)

    details = [f"analysis {a!r} added" for a in current_rows if a not in published_rows]
    details += [f"analysis {a!r} removed" for a in published_rows if a not in current_rows]
    for analysis_id, row in current_rows.items():
        before = published_rows.get(analysis_id)
        if before is not None and before != row:
            columns = [c for c in dict.fromkeys([*published_columns, *current_columns]) if before.get(c) != row.get(c)]
            details.append(f"analysis {analysis_id!r} changed ({', '.join(columns)})")
    details += [f"analysis {a!r} newly excluded" for a in sorted(excluded_now - excluded_then)]
    details += [f"analysis {a!r} no longer excluded" for a in sorted(excluded_then - excluded_now)]
    details += [
        f"analysis {a!r} exclusion reason changed" for a in sorted(excluded_then & excluded_now)
        if reasons_then[a] != reasons_now[a]
    ]
    if published_columns != current_columns and not details:
        details.append(f"columns {published_columns} became {current_columns}")
    if not details:
        details.append("the build manifest's rows were reordered")
    return [*recorded, f"{store_id}: membership: {'; '.join(details)}; {INCREMENT_POINTER}"]


def _derived(analyses_path: Path) -> tuple[list[str], dict[str, dict[str, str]], list[str], set[str]]:
    """The derived build manifest of `analyses_path`: columns, rows by id, their order, excluded ids."""
    with tempfile.TemporaryDirectory() as scratch:
        derived, sidecar = Path(scratch) / "analyses.tsv", Path(scratch) / "exclusions.json"
        manifest.materialise_build_manifest(analyses_path, derived, sidecar)
        columns, rows = _manifest_rows(derived)
        return columns, rows, list(rows), _excluded(sidecar)


def increment_changes(
    b: Bundle,
    number: int,
    artifact_root: Path | str,
    *,
    splice_report: dict[str, Any] | None = None,
) -> list[str]:
    """Why accepted increment `number` may not be published on `b`'s published Store (ADR 0045 §5).

    Empty only when the bundle still plans its published Store; the increment
    is its one open increment and is accepted; folding it gives a bundle the
    contract passes; the folded membership differs from the published `work/`
    files by exactly the declaration; and, given the splice's report, the
    splice added and dropped exactly the declared Analyses. A pure function of
    the bundle, the published `work/` files and the report: no Store is opened.
    """
    root = Path(artifact_root)
    store_id = b.store_id
    name = increment_module.directory_name(number)
    # The walk compares membership only once a phase has published; an
    # increment is only ever published onto a published Store, so compare it here too.
    changes = list(dict.fromkeys([*published_store_changes(b, root), *_membership_changes(b, root)]))
    if changes:
        return changes
    contract = increment_module.check(b)
    if contract:
        return [f"{store_id}: {error}" for error in contract]
    try:
        inc = increment_module.get(b, number)
    except increment_module.IncrementError as exc:
        return [str(exc)]
    if inc.status != "accepted":
        return [f"{store_id}: increment {name} is {inc.status!r}; only an accepted increment is published"]

    try:
        texts = increment_module.fold(b, number)
        removed = increment_module.fold_removals(b, number)
    except increment_module.IncrementError as exc:
        return [f"{store_id}: increment {name} cannot fold: {exc}"]
    with tempfile.TemporaryDirectory() as scratch:
        folded_root = Path(scratch) / store_id
        shutil.copytree(
            b.root, folded_root, symlinks=True,
            ignore=lambda directory, _names: (
                [increment_module.INCREMENTS_DIRNAME] if Path(directory) == b.root else []
            ),
        )
        for relative, text in texts.items():
            destination = folded_root / relative
            # Retain unrelated input links for bundle.check, but never follow a link
            # when overlaying a folded file in this private scratch copy.
            try:
                paths.require_unlinked_stage_path(destination, folded_root)
            except paths.StageIsolationError as exc:
                return [f"{store_id}: increment {name} cannot fold {relative}: {exc}"]
            destination.parent.mkdir(parents=True, exist_ok=True)  # the bundle's first sidecar
            record_files.write_text(destination, text)
        for relative in removed:
            # Only a not-imputed table whose last name the increment drops (#618).
            destination = folded_root / relative
            try:
                paths.require_unlinked_stage_path(destination, folded_root)
            except paths.StageIsolationError as exc:
                return [f"{store_id}: increment {name} cannot fold {relative}: {exc}"]
            destination.unlink()
        folded = bundle_module.load(store_id, registry_root=folded_root.parent)
        errors = list(bundle_module.check(folded))
        if errors:
            return [f"{store_id}: the bundle folded with increment {name} fails the contract: {e}" for e in errors]
        _, new_rows, new_order, new_excluded = _derived(folded_root / "analyses.tsv")

    published_p = paths.build_manifest_path(store_id, root=root)
    try:
        old_excluded = _excluded(paths.build_manifest_sidecar_path(store_id, root=root))
    except ValueError as exc:
        return [f"{store_id}: membership cannot be compared: {exc}"]
    _, old_rows = _manifest_rows(published_p)
    _, inc_rows = inc.rows()
    added = [
        r["analysis_id"] for i, r in enumerate(inc_rows)
        if not manifest.classify_exclusion(r.get(manifest.EXCLUDE_COLUMN), i, r.get("analysis_id") or "")
    ]
    refused = {r["analysis_id"] for r in inc_rows} - set(added)
    dropped = set(inc.drop_ids)
    # A replacement is dropped and added in one splice; a re-admission leaves the excluded set
    # (ADR 0046 §8, §11). Both are kept apart from the drops so neither reads as one.
    replaced = set(inc.replaced_ids)
    readmitted = set(inc.readmitted_ids)
    expected_order = [a for a in old_rows if a not in dropped | replaced] + added
    if new_order != expected_order:
        changes.append(
            f"{store_id}: increment {name}: the folded membership is {len(new_order)} Analyses in another "
            f"order than the published ones less its drops plus its additions ({len(expected_order)})"
        )
    for analysis_id, before in old_rows.items():
        after = new_rows.get(analysis_id)
        if after is None or analysis_id in dropped | replaced:
            continue
        keep = {k: v for k, v in before.items() if k != manifest.ANALYSIS_INDEX_COLUMN}
        now = {k: v for k, v in after.items() if k != manifest.ANALYSIS_INDEX_COLUMN}
        for column in increment_module.FIRST_USE_COLUMNS - keep.keys():
            # The increment brings the column, at its first use: a kept row holds its default there.
            if now.get(column, "") == increment_module.FIRST_USE_ROW_COLUMNS.get(column, ""):
                now.pop(column, None)
        if keep != now:
            changes.append(f"{store_id}: increment {name}: kept analysis {analysis_id!r} changed")
    expected_excluded = (old_excluded - readmitted) | dropped | refused
    if new_excluded != expected_excluded:
        changes.append(
            f"{store_id}: increment {name}: the folded exclusions differ from the published ones by "
            f"{sorted(new_excluded ^ expected_excluded)}, which it does not declare"
        )
    if splice_report is not None:
        for key in ("added", "dropped"):
            if not isinstance(splice_report.get(key), list):
                return [*changes, f"{store_id}: increment {name}: the splice report must list `{key}`, even empty; "
                        f"it gives {splice_report.get(key)!r}"]
        if (replaced or "replaced" in splice_report) and not isinstance(splice_report.get("replaced"), list):
            return [*changes, f"{store_id}: increment {name}: the splice report must list `replaced` for an "
                    f"increment that replaces; it gives {splice_report.get('replaced')!r}"]
        reported_added = set(splice_report["added"])
        reported_dropped = set(splice_report["dropped"])
        reported_replaced = set(splice_report.get("replaced") or [])
        if reported_replaced != replaced:
            changes.append(
                f"{store_id}: increment {name}: the splice replaced {sorted(reported_replaced)}, "
                f"not the declared {sorted(replaced)}"
            )
        if reported_added != set(added):
            changes.append(
                f"{store_id}: increment {name}: the splice added {sorted(reported_added)}, "
                f"not the declared {sorted(added)}"
            )
        if reported_dropped != dropped | replaced:
            declared = f"the declared {sorted(dropped)}" if not replaced else (
                f"the declared drops {sorted(dropped)} and replacements {sorted(replaced)}"
            )
            changes.append(
                f"{store_id}: increment {name}: the splice dropped {sorted(reported_dropped)}, not {declared}"
            )
        # Each replaced id is in the spliced release once: its published copy kept no index
        # (`analysis_map` maps a source id to its new index, None when it left), and its new one
        # is among the added (ADR 0046 §11). The engine's proof checks it holds the new data.
        mapped = splice_report.get("analysis_map")
        if isinstance(mapped, dict):
            changes += [
                f"{store_id}: increment {name}: the splice kept the published {a!r} beside its replacement "
                f"(analysis_map gives it index {mapped[a]!r})"
                for a in sorted(replaced) if mapped.get(a) is not None
            ]
        if splice_report.get("n_analyses_after") != len(new_order):
            changes.append(
                f"{store_id}: increment {name}: the splice reports n_analyses_after "
                f"{splice_report.get('n_analyses_after')!r}, the folded manifest has {len(new_order)}"
            )
    return changes


def bundle_changes(b: Bundle, artifact_root: Path | str) -> list[str]:
    """How a bundle that completes its own Store no longer plans the Store its release published.

    Empty for any other bundle, for a release that has not published, and for
    one whose bundle has only gained a `complete` block or changed its post
    steps.
    """
    if not b.completes_own_store:
        return []
    root = Path(artifact_root)
    changes = published_store_changes(b, root)
    # Completing a converted Store is refused for its indel spelling (#527):
    # a rule of completion, so it is this caller's, not the shared walk's.
    try:
        completion = _read_record(paths.record_path(b.store_id, REGISTER_STEPS[COMPLETION_PHASE], root=root))
        build = _read_record(paths.record_path(b.store_id, REGISTER_STEPS[BUILD_PHASE], root=root))
    except ValueError:
        return changes  # the walk has reported why it cannot be read
    if build is not None and completion is None:
        changes += _indel_order_changes(b, build)
    return changes


def published_store_changes(b: Bundle, artifact_root: Path | str) -> list[str]:
    """How any bundle no longer plans the Store its release published: the one phase walk (#305, #528).

    The published phases' Store-writing steps and, for a rewritten release,
    its `rewrite-release` record (#527), and the build phase's membership,
    against their records. `bundle_changes` holds a bundle that
    completes its own Store to it; adding post steps in place (ADR 0044) holds
    every release to it. The scope is the caller's.
    """
    root = Path(artifact_root)
    changes: list[str] = []
    try:
        renamed = _published_rename(b, root)
    except ValueError:
        renamed = None  # the walk below reports why the record cannot be read
    for phase, register_step in REGISTER_STEPS.items():
        try:
            register = _read_record(paths.record_path(b.store_id, register_step, root=root))
        except ValueError as exc:
            # It exists, so the phase published; its steps cannot be compared.
            changes.append(f"{b.store_id}: {phase} phase cannot be compared: {exc}")
        else:
            if register is None:
                continue
            inputs = _registered_inputs(register)
            changes += _rewrite_changes(b, phase, register, inputs, root)
            changes += _phase_changes(b, phase, register, inputs, root, renamed=renamed)
        if phase == BUILD_PHASE:
            changes += _membership_changes(b, root)
    return changes


def refuse_changed_bundles(
    store_ids: Iterable[str],
    *,
    registry_root: Path | str,
    artifact_root: Path | str,
    forced: Iterable[str] = frozenset(),
    held: Iterable[str] = frozenset(),
    parents: bool = True,
) -> frozenset[str]:
    """Refuse a run of any buildable bundle that no longer plans the Store it published (#305).

    `store_ids` are the releases the run may touch. With `parents`, the
    parents a run naming a two-id child schedules are checked with them. A
    forced release is let through, to be rebuilt from its bundle as it now
    stands.

    A release in `held`, whose lock another live run holds, is not checked
    now, because its records are that run's to rewrite, and it is returned.
    The caller must check each returned release once it holds its lock, before
    any job runs, or refuse the run: a release is never let through unchecked.
    """
    forced_ids = frozenset(forced)
    held_ids = frozenset(held)
    deferred: set[str] = set()
    pending = sorted(set(store_ids))
    seen: set[str] = set()
    changes: list[str] = []
    rescaled: list[str] = []
    while pending:
        store_id = pending.pop(0)
        if store_id in seen or not paths.is_valid_store_id(store_id):
            continue
        seen.add(store_id)
        loaded = bundle_module.load(store_id, registry_root=registry_root)
        if loaded.derived_from and parents:
            pending.append(loaded.derived_from)
        if store_id in forced_ids:
            rescaled += unapplied_corrections(loaded)
        if store_id in forced_ids or not bundle_module.is_buildable(loaded) or not loaded.completes_own_store:
            continue
        if store_id in held_ids:
            deferred.add(store_id)
            continue
        changes += bundle_changes(loaded, artifact_root)
    if rescaled:
        listed = "\n".join(f"  {line}" for line in rescaled)
        raise AmendmentError(
            "Refusing to rebuild: these releases carry an accepted effect-scale correction (ADR 0046 §10) that "
            "the bundle's rows and sources do not apply. A rebuild would store their effects on the scale the "
            f"correction undid, under the corrected labels:\n{listed}\n"
            "Nothing was written. A rebuild waits until the bundle is generated under "
            "release_policy.effect_scale_decisions from the repaired sources (ADR 0046 §9)."
        )
    if changes:
        listed = "\n".join(f"  {change}" for change in changes)
        raise AmendmentError(
            "Refusing to run: these bundles, which complete their own Store, no longer plan the Store "
            "their release published. ADR 0037 allows one amendment, an Observed-Only bundle gaining a "
            f"`complete` block; another build or completion is a new Store id (ADR 0004), and a membership "
            f"change under this id is an accepted Increment Bundle (ADR 0045):\n{listed}\n"
            "Nothing was written. `--config force=1` rebuilds a named release from its bundle as it "
            "now stands (#195)."
        )
    return frozenset(deferred)


#: The bundle's record of the repaired sources its rows read (ADR 0046 §9), written by Manifest
#: Generation (``candidate_workflow.SOURCE_REPAIRS_SIDECAR``) when any Analysis reads one.
SOURCE_REPAIRS_SIDECAR = bundle_module.SOURCE_REPAIRS_SIDECAR
#: The rescale bases whose factor is in the source's bytes, so only a repaired copy applies it.
#: ``undo_sd`` and ``label_only`` are applied by the rows' scale columns alone: the build divides by
#: ``original_sd`` only when a row gives one.
_REPAIRED_BASES = frozenset({"linear_0_1"})


def unapplied_corrections(b: Bundle) -> list[str]:
    """Each accepted effect-scale correction the bundle's inputs do not apply, named for a refusal.

    A rebuild applies a correction when, for every Analysis it rescaled that the bundle still
    builds, the row's scale columns are those the correction left, and a basis whose factor is
    in the source's bytes (``linear_0_1``) reads the copy repaired for it: ``source_repairs.tsv``
    names that repair, and the bytes it names are the row's ``checksum``.
    """
    try:
        published, placed = increment_module.correction_placements(b, increment_module.load(b))
    except increment_module.IncrementError as exc:
        return [f"{b.store_id}: {exc}"]
    if not placed:
        return []
    history = [entry for entry, _count in placed]
    # Publication order, as the fold applies it: a correction governs an Analysis's row only
    # when that row was in the Store it rescaled. A replacement published after it is its own.
    since = increment_module.row_publications(published)
    try:
        rows = _built_rows(b.analyses_path)
        repairs = _source_repairs(record_files.stored(b.root / SOURCE_REPAIRS_SIDECAR))
    except (OSError, ValueError) as exc:
        return [f"{b.store_id}: {exc}"]
    corrected: dict[str, dict[str, str]] = {}
    bases: dict[str, dict[str, Any]] = {}
    origin: dict[str, Mapping[str, Any]] = {}
    for entry, count in placed:
        for item in entry.get("rescaled") or []:
            if not isinstance(item, Mapping):
                continue
            analysis_id = str(item.get("analysis_id"))
            if since.get(analysis_id, 0) > count:
                continue  # a later increment's row: the correction did not rescale it
            corrected.setdefault(analysis_id, {}).update({str(k): str(v) for k, v in (item.get("to") or {}).items()})
            bases.setdefault(analysis_id, {})[str(item.get("basis"))] = item.get("factor")
            origin[analysis_id] = entry
    unapplied: dict[int, list[str]] = {}
    for analysis_id in sorted(corrected):
        row = rows.get(analysis_id)
        if row is None:
            continue  # the bundle no longer builds it
        reason = _unapplied(analysis_id, row, corrected[analysis_id], bases[analysis_id], repairs.get(analysis_id))
        if reason:
            unapplied.setdefault(id(origin[analysis_id]), []).append(reason)
    lines = []
    for entry in history:
        reasons = unapplied.get(id(entry))
        if reasons:
            lines.append(
                f"{b.store_id}: {entry.get('release_id')} rescaled {len(entry.get('rescaled') or [])} Analyses from "
                f"{(entry.get('table') or {}).get('path')}; the bundle does not apply it to {len(reasons)}: "
                + "; ".join(reasons[:5]) + ("; ..." if len(reasons) > 5 else "")
            )
    return lines


def _unapplied(analysis_id: str, row: Mapping[str, str], to: Mapping[str, str], bases: Mapping[str, Any],
               repair: Mapping[str, str] | None) -> str:
    """Why a rebuild from this row would not give what the correction gave, or blank."""
    differ = sorted(k for k, v in to.items() if k in row and row[k] != v)
    if differ:
        return f"{analysis_id}'s row has " + ", ".join(f"{k}={row[k]!r} (corrected: {to[k]!r})" for k in differ)
    # A bundle may lack the label columns, which a correction never adds: a rebuild would drop what it set.
    lost = sorted(k for k in correction_review.EFFECT_LABEL_COLUMNS if to.get(k) and k not in row)
    if lost:
        return f"{analysis_id}'s row has no " + ", ".join(f"{k} (corrected: {to[k]!r})" for k in lost)
    for basis in sorted(set(bases) & _REPAIRED_BASES):
        rescaled = f"{analysis_id} was rescaled by {basis} (x{_factor(bases[basis])})"
        if repair is None or repair.get("repair") != basis:
            return f"{rescaled}, and {SOURCE_REPAIRS_SIDECAR} names no {basis} copy of its source"
        if repair.get("sha256") != row.get("checksum"):
            return f"{rescaled}, and its row reads {row.get('checksum')!r}, not the {basis} copy {repair.get('sha256')!r}"
        # The copy's factor is its own case fraction's: it must be the one the row's counts give (#643).
        if not repair.get("parameters"):
            return f"{rescaled}, and its {basis} copy records no parameters to hold to the row's counts"
        try:
            recorded = bundle_module.parse_repair_parameters(repair["parameters"])
        except ValueError as exc:
            return f"{rescaled}, and its {basis} copy's {exc}"
        differs = bundle_module.repair_parameters_differences(
            basis, recorded, row.get("n_cases", ""), row.get("n_controls", ""))
        if differs is None:
            return f"{rescaled}, and its row has no positive case and control counts to hold the copy to"
        if differs:
            return (f"{rescaled}, and its {basis} copy was made with {'; '.join(differs)} as its row's counts "
                    f"{row.get('n_cases')} and {row.get('n_controls')} give")
    return ""


def _factor(value: Any) -> str:
    try:
        return f"{float(value):.4g}"
    except (TypeError, ValueError):
        return str(value)


def _built_rows(path: Path) -> dict[str, dict[str, str]]:
    """The bundle's ``analyses.tsv`` rows it builds, by id."""
    with record_files.open_text(path) as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        return {r["analysis_id"]: r for r in reader
                if (r.get("exclude_from_build") or "").strip().lower() not in {"true", "1", "yes"}}


def _source_repairs(path: Path) -> dict[str, dict[str, str]]:
    """``source_repairs.tsv`` by id, or nothing when the bundle reads no repaired source."""
    if not path.is_file():
        return {}
    with record_files.open_text(path) as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        missing = {"analysis_id", "repair", "sha256"} - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{SOURCE_REPAIRS_SIDECAR} lacks {', '.join(sorted(missing))}")
        return {r["analysis_id"]: r for r in reader}


__all__ = [
    "AmendmentError",
    "INCREMENT_POINTER",
    "bundle_changes",
    "increment_changes",
    "live_increments",
    "membership_changes",
    "observed_data_changes",
    "published_store_changes",
    "refuse_changed_bundles",
]
