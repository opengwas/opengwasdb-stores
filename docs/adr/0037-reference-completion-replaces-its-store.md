# Reference completion replaces its Store under the same id

Status: accepted

Supersedes [0007](0007-reference-completion-as-release-lineage.md).

**Amended by [0040](0040-association-coverage-is-declared-in-the-release-bundle.md).** A recorded build argv that names no `--association-coverage` matches a plan that differs only by the declaration-derived coverage pair; the exact-argv rule is otherwise unchanged.

**Amended by #428** (below). A recorded build argv that names no `--admission-record` matches a plan that differs only by the composed Admission record pair, and `register` accepts it too; the exact-argv rule is otherwise unchanged.

ADR 0007 published a reference-completed Store under a second id, derived from
its Observed-Only parent. For UKB-B that is OGS-00009 (observed, 33 GB) beside
OGS-00010 (completed, 47 GB). Every observed cell is stored twice, and each
completed Store costs a second registry id, a second Release Bundle and a second
Store Release Build run.

Completion cannot be an in-place addition the way the Top-Hit Index, Rho Matrix
and Indexed Variant Subsets are. opengwasdb ADR 0061 allows in-place additions
only when they can be deleted, an unaware reader still reads correctly, and no
query answer changes. Completion fails all three: default queries include
imputed associations (opengwasdb ADR 0012), and the axis becomes source ∪
reference panel (opengwasdb ADR 0022), so every Variant Index moves.

Completion is still a replacement rather than an addition. The completed Store
contains everything its parent held: completion copies each observed cell across
in the source's own encoding (opengwasdb ADR 0038 §4), and the imputed mask
keeps imputed cells apart. `observed_only=True` returns the parent's
associations on every query path. Store Release Build can already replace a
published Store safely: the forced-run transaction of #195 stages the new Store,
sets the old one aside, swaps them, and archives the old records.

**Amended 29 December 2026** (below, accepted by the owner). A published completed release may be completed again from its own observed associations, without a rebuild from source.

## Decision

1. **A reference-completed Store has one id and is published twice.**
   - Store Release Build first builds and publishes the Observed-Only Store as
     usual, so it is queryable while completion runs.
   - Completion then reads that published Store and writes to the id's staged
     path, `store.opengwasdb.partial`. Its Top-Hit, Rho, overview and
     validation steps run there.
   - Publication replaces the Observed-Only Store through the existing
     replacement transaction.
   - The bundle declares both phases, and there is no `derived_from` parent.
   - A Store already built and published as Observed-Only can be completed
     later. Its accepted `observed_only` bundle may gain a `complete` block
     and switch to `completion_state: reference_completed`. This is the only
     amendment an accepted bundle allows. The amended build phase must still
     plan exactly the argv recorded for the published Store, with unchanged
     membership, so completing it schedules no rebuild.
   - *Clarified 8 Dec 2026 (#606):* the Rho Matrix, the Clumps (with their LD
     Store mappings) and the Indexed Variant Subsets such a bundle declares
     are planned in its completion phase only. Planned in the build phase as
     well, a bundle that gains them after its Observed-Only Store was
     published would stale that phase, which the release refuses to re-run
     over a published Store, and they would only be replaced by the
     completion phase's.

2. **An automated observed-view check gates the swap.** It runs after
   validation and before publication. Any failure refuses the publication and
   leaves the Observed-Only Store in place. Under ADR 0023 this repository
   never inspects a Store's internals, so the check is an `opengwasdb` command.
   Store Release Build plans it as a step and records its verdict.
   - **Exhaustive part:** the published Store's ALIDs all map into the staged
     Store's axis with their order preserved, and both list the same Analyses
     in the same order.
   - **Sampled part:** whole chunk-rows across all Analyses, because a Dense
     read costs a full chunk however few cells it uses. The sample has a seeded
     random stratum (1,000 chunk-rows by default) plus deliberate strata at
     chromosome starts and ends, the final partial chunk-row, and the
     completion writer's band boundaries. In every sampled band:
     - each observed cell has identical decoded Z, SE and EAF and is not marked
       imputed;
     - no previously missing cell is observed;
     - no inserted panel row carries an observed cell.
   - **Record:** the verdict carries the seed, the sample and the counts, and
     is kept as the step's record.
   - **Scope:** the check covers Dense Stores, Hybrid Stores, whose
     Dense Component it checks as above and whose Overflow it checks too
     (Clarified by #333 below), and Ragged Stores, which it checks Analysis
     by Analysis (Clarified by #336 below).

3. **The replaced Observed-Only Store is deleted, not archived.** Unlike a
   forced re-run, the swap deletes the replaced Store's arrays once the new
   Store is in place. The replaced release's records and Validation Record are
   still archived under `replaced/<stamp>/`, so the change is dated and its
   evidence kept.

## Evidence: OGS-00009 → OGS-00010

This check was run by hand against the existing two-id pair on 2026-10-21, with
opengwasdb 0.3.0 (seed 20261021). It took 684 s, a median of 0.61 s per band.
The prototype is `tools/benchmarks/observed-view-check.py`, and its summary
is `docs/benchmark-output/ogs00009_ogs00010_observed_view_check.json`. The
implementation is specified in #302.

- **Exhaustive axis map:** all 9,847,701 parent variants were found in the
  13,549,988-variant child, in order. The child has 3,702,287 inserted panel
  rows. Mapping the full axis took about 4 s.
- **Sample:** 1,077 of the parent's 9,848 chunk-rows. 1,000 were random
  (10.2% of the grid). 79 came from the edge strata: 24 chromosome edges, the
  final partial chunk-row and 54 writer-band boundaries; 2 of these were also
  drawn at random. Together they cover 1,076,701 parent variants × 2,024
  Analyses: 2,179,242,824 cells, of which 1,250,967,477 are observed in the
  parent.
- **Result:** no differences.
  - 0 mismatches in Z, SE or EAF; the largest absolute difference was 0.0.
  - 0 observed cells were marked imputed or missing in the child.
  - 0 parent-missing cells were observed in the child.
  - 0 observed cells on the 530,140 inserted rows in sampled spans.
  - 330,861,006 parent-missing cells were imputed in the child, as expected.
- **Power:** a defect in 30 or more of the 9,848 chunk-rows would have
  appeared in the random stratum with at least 95% probability. A defect
  confined to fewer chunk-rows than that cannot be excluded by sampling.
- **Negative control:** with the row map shifted by one, about 99% of cells
  mismatched on Z, SE and EAF, and 0.2–0.3M cells were reported in each
  direction between observed and imputed or missing.

## Considered options

- **Two ids, with the parent's Store deleted once the child validates.**
  Rejected. It still costs a second id and bundle for every completed Store,
  and a `superseded` parent bundle can never be rebuilt (`BUILDABLE_STATUSES`).
- **Complete before publishing anything.** This would build the Observed-Only
  Store unpublished in the Work Root and publish once. Rejected: nothing is
  queryable during a long completion. Supporting it as well would mean a second
  path beside this one.
- **Store completion as extra arrays beside the observed planes.** Rejected:
  every query would merge two components. opengwasdb removed Ragged Overflow
  from Dense completion for exactly this cost (ADR 0022).
- **Archive the replaced Store as a forced re-run does.** Rejected: the archive
  is the duplicate this decision removes, and the completed Store contains its
  data.
- **Keep both Stores published** (ADR 0007, the status quo). Rejected: 33 GB
  for UKB-B alone, for data the completed Store already serves.

## Consequences

- **An id's default answers change once.** Before completion they are
  observed-only; afterwards they include imputed associations, and Variant
  Indices are renumbered. The observed associations themselves do not change
  (Evidence), so anything computed on the interim Store can be reproduced with
  `observed_only=True`, matched by ALID (opengwasdb ADR 0061). The archived
  records date the switch.
- **The completed release needs its own release id.** opengwasdb ADR 0011
  already keeps the Store identity and gives the completed release a new
  release identity. The planner currently passes the store id as
  `--release-id` for every step, so the completion phase must pass a distinct
  one. The registry id names the Store.
- **The swap is unsafe for a process holding the Store open.** A long-running
  reader keeps cached array metadata. After the swap it would read the new
  chunks through the old shapes and return wrong values without raising an
  error. Forced re-runs already carry this risk; completion makes replacement
  routine rather than exceptional.
- **opengwasdb needs one new command: the observed-view check** (opengwas/opengwasdb#289).
  - Staging and publication belong to Store Release Build, so no "publish or
    keep in work" flag is needed. Builds already write to
    `store.opengwasdb.partial`, and `register` publishes.
  - `on_panel` already marks panel rows.
  - Two follow-ups are optional:
    - persist which rows came from the source (completion builds this map as
      `out_to_src`, then discards it). Re-deriving the Observed-Only Store
      would then be exact rather than inferred from "rows with an observed
      cell". That inference held for all 1,076,701 sampled rows;
    - let completion take a completed Store as its source and drop the imputed
      cells. Re-imputing against a new panel would then not need a rebuild.
- **Re-completing against a new panel** rebuilds the Observed-Only Store from
  the bundle, which stays buildable, then completes again. With the second
  follow-up it would instead complete straight from the current Store.
- **Store Release Build changes:**
  - **Bundle contract:** `reference_completed` no longer requires
    `derived_from`, and `build.yaml` carries both the `build` and `complete`
    blocks.
  - **Planner:** two phases under one id, with the completion's source being
    the id's own published Store and per-phase step records.
  - **Steps:** the observed-view check runs before `register` in the
    completion phase, and the replacement deletes the old Store's arrays.
  - **Master list:** it reports the completion state of the Store actually
    published.
- **Existing two-id pairs are not migrated by this decision.** OGS-00009 and
  OGS-00010 are both still `candidate`, so they can be folded into one id
  without touching an accepted release.
- **Bundle immutability gains one exception.** CONTEXT.md and ADRs 0014 and
  0031 say an accepted Release Bundle is immutable. Under Decision 1, an
  accepted `observed_only` bundle may gain a `complete` block. Any other change
  is still refused. That is what lets Stores built before this decision be
  completed later under their own ids.
- **CONTEXT.md needs updating if this is accepted.** Store Release currently
  reads "versioned, immutable", and Release Lineage lists reference-completed
  releases. Both need to say that completion replaces an id's Store once, as a
  new release of the same Store. The "immutable once accepted" wording for
  Release Bundles needs the one exception above.

## Clarified by #305

The amendment rule of Decision 1 is enforced before any job runs, as follows.

- **Scope.** Only a release whose bundle now completes its own Store, and
  whose build phase has published (`records/register.json`), is checked.
  Observed-only and two-id releases get no check, as before.
- **Baseline.** The published release's records, never its Store, and only
  what made that Store:
  - the recorded argv of the build phase's Store-writing steps
    (`variant-reference` if planned, and `build`);
  - the membership the Store was built from, its derived build manifest
    and the Analyses it excludes;
  - once the completion phase has published, the recorded argv of its
    `complete`.

  Post steps of either phase (`top-hits`, `rho`, Indexed Variant Subsets,
  overview, validation) are re-runnable in-place additions (ADR 0034,
  opengwasdb ADR 0061). A new declaration, or a planner that has moved on
  since, is not a change to the Store. So "plan exactly the argv recorded
  for the published Store" means the argv that wrote it.
- **Left to review.** `release.yaml`'s prose and provenance. No code
  enforces accepted-bundle immutability for those fields, for any bundle.

## Clarified by #333

A Hybrid release completes its own Store too. The planner admits it as it
does a Dense one, with `complete-hybrid`. (A Ragged release was still refused
until #336, below.)

- **What the check covers in a Hybrid Store.** Completion changes both
  components. An Overflow association at a variant the LD panel adds to the
  Dense axis moves into the Dense Component as an observed cell (a crossover),
  and the Overflow is rebuilt without it. So an inserted panel row may carry
  an observed cell after all, but only a crossover. opengwasdb#295 checks:
  - the Dense and shared axes, exhaustively;
  - every crossover against its source value;
  - the Dense Component by the sample of Decision 2, with crossovers set aside;
  - a seeded sample of whole Overflow Analyses, association by association;
  - every Analysis's Overflow count, less its crossovers.
- **One step for both layouts.** The check's step and argv are the same as a
  Dense release's. `--n-random` draws 1,000 chunk-rows of the Dense Component
  and 1,000 Overflow Analyses from the same seed. The command reads the layout
  from the two Stores.
- **The gate on the runtime is the pin.** A core whose check compares only
  Dense pairs offers the same command, so probing for it cannot refuse it. The
  release entry point refuses any core but the pinned revision, which has
  #295.
- **No resume.** `complete-dense` keeps a checkpoint and resumes after an
  interruption; `complete-hybrid` does not, so an interrupted Hybrid
  completion starts again from the published Observed-Only Store.

## Clarified by #336

A Ragged release completes its own Store too, with `complete-ragged`. With
it, every layout can.

- **What the check covers in a Ragged Store.** There is no grid of
  chunk-rows, and completion rebuilds the variant axis, so opengwasdb#296
  matches by ALID:
  - every source variant in the completed axis, and the same Analyses in
    both, exhaustively;
  - a seeded sample of whole Analyses (`--n-random` of them, from the same
    seed). In each, every observed association keeps its decoded Z, SE and
    EAF and is not marked imputed, no association the source lacks is
    observed, and every imputed association lies in a region completion
    retained.
- **The check needs the panel.** Retained regions are not stored as
  coordinates; the check rebuilds them from the LD panel completion used,
  and refuses a Ragged pair without it. So for a Ragged release the planner
  passes the `complete` block's `ld-panel` to the check step, and refuses a
  `complete` block without one. Dense and Hybrid steps are unchanged.
- **The registry requires the ancestry.** Neither command needs it:
  `complete-ragged` defaults to `EUR`, and the check reads the ancestry from
  the completed Store's manifest. But a silent `EUR` default could complete a
  non-EUR Store against the wrong panel. So a completing Ragged bundle must
  declare `ancestry` too, the planner refuses one that does not, and the
  check is given it and cross-checks it against the completed Store's
  record.
- **SE is compared exactly.** Before opengwasdb `v0.6.2`, `complete-ragged`
  refit and re-quantised SE stored as `int8_residual`, which on real data moved
  observed SE slightly, so a Ragged Store whose SE is stored that way, as
  OGS-00006's is, failed the check. From `v0.6.2` it codes every cell against
  the source's `se_coefficients`, and observed SE comes through exactly
  (opengwas/opengwasdb#301, its ADR 0078). The check stays strict.
- **No resume and no extra steps.** `complete-ragged` keeps no checkpoint, so
  an interrupted completion starts again from the published Observed-Only
  Store. It builds its Top-Hit Index inline and writes the format-0.2.0
  `by_variant` index, which validation audits; a Ragged Store has no overview
  and no Indexed Variant Subsets. Its completion phase is `complete`,
  validation and the check.

## Amendment (stores#428): a build record from before `--admission-record`

From opengwasdb 0.5.0 every builder requires `--admission-record DIR`
(opengwas/opengwasdb#357, opengwasdb ADR 0072), so `plan()` composes
`--admission-record <artifact-root>/<id>/store.opengwasdb.admission` on every
build step. Every Store published before #428 has a `build` record that names
none. Read as a change, that refuses the one amendment this ADR allows to all
seven published single-id releases (OGS-00009, -11, -12, -13, -14, -15 and
-17). It also fails `register`'s drift check whenever a published Store's
build phase registers again, such as after a new Indexed Variant Subset.
Neither is a rebuild. The owner ruled on 5 Nov 2026 to tolerate such records
rather than rebuild their Stores.

**Why it is safe.** The flag only names where the builder writes its
Association Admission record: a side record of what each Analysis examined,
admitted and dropped. The record sits beside the Store, outside it, and
publication does not move it. The Store's bytes and `format_version` do not
depend on it. A Store built before the flag was built without the record, by
an engine that wrote none, and its data are what they were.

**What is tolerated, and nothing else.** A recorded argv equal to the plan
without the one `--admission-record` pair, at the path `plan()` composes for
the record's own artifact root (`plan.planned_before_admission_record`):

- the amendment check accepts it, and for a Ragged record that also predates
  #341, the plan without both pairs (ADR 0040's exception, unchanged);
- `register`'s drift check accepts it, with the executed argv's staging
  normalised first.

A record that names an Admission record at any path is compared whole, as is
every other token. Like #341's, the exception is one-directional: a record
cannot name a record its build never wrote, and a build at the current pin
cannot run without the flag. So the only records it admits are ones written
before #428.

**The archived revisions are built through a shim.** The workflow suite
builds a Store with this repository's code from before #304 and from before
#341, to prove such a Store is completed or kept, not rebuilt or refused.
Neither revision can name the flag the pinned runtime requires. A test-only
`opengwasdb` on `PATH` adds it to the builder's argv, as one already added
#341's coverage. The records are still that revision's own, naming neither
token.

## Amendment (stores#527): a published 0.3.0 release completes under its own id

Two routes leave a 0.3.0 Observed-Only Store published under its id: a rebuild
with this engine (OGS-00024 to -27, -32, -33), and a conversion published by
`publish-rewrite` (ADR 0043; OGS-00016). Both may gain a `complete` block and
complete under their own id, unforced, as this ADR already allows. The
engine's completion reads a `0.3.0` source of either route, and
`runtime.WRITABLE_FORMAT_VERSIONS` now includes `0.3.0`. A parent at `0.2.1` or
older is refused as before.

**A rebuilt release** is unchanged: its `build` record is this repository's
own, and the check compares it as it always did.

**A converted release.** The conversion did not run this repository's `build`,
so its recorded `build` argv is the one that wrote the `0.2.0` Store. That
record is still the Store's data lineage, and `publish-rewrite` keeps it in the
publishing phase's `inputs` beside the new `rewrite-release` record. So the
amendment check keeps holding `variant-reference` and `build` to the records of
the release the conversion converted, and the membership to the manifest it
was built from. It adds one requirement: when the phase's register record
lists the `rewrite-release` record or carries a `rewrite` block, that record
must exist, be readable, be the `rewrite-release` step, and name this Store.
A record that lists one without the other, or fails any of these, is refused.
No new record is written; the check reads what ADR 0043's route already
leaves. Decided on the owner's 25 Nov 2026 ruling on
[#520](https://github.com/opengwas/opengwasdb-stores/issues/520#issuecomment-7163972259)
(stream D: OGS-00016 is completed after conversion).

**A conversion that records `variant_table.indel_order` is refused**
(owner's decision, 25 Nov 2026,
[#520 comment 7185997253](https://github.com/opengwas/opengwasdb-stores/issues/520#issuecomment-7185997253)
item 2: OGS-00016 stays Observed-Only after conversion and is completed only after a rebuild
from source). Such a Store may spell
indels sorted, the engine's completion reads it regardless of
`converted_from`, and it adds panel indels spelt reference first beside them,
so an overlapping deletion can appear under two ALIDs. The registry learns the
deviation from the register record `publish_rewrite` wrote
(`rewrite.deviations`, the rules the validator reported as the conversion's
recorded deviations), never from `manifest.json` (ADR 0023). The check refuses
before anything is written, names the deviation and the remedy, and stops once
the completion phase has published. A converted release with no such deviation
completes as above. Both references to the rewrite, `rewrite.record` and the
`inputs` entry, must identify this Store's own `rewrite-release` record (a
relocated artifact root is allowed): `rewrite: null`, a block without
`record`, or an input naming another Store's record is refused.

**Limit of this check.** A release whose register record carries neither
marker is treated as an ordinary release. A register refresh that loses the
lineage is the registry's to prevent (#528).

## Amendment (stores#665): a completed release is completed again from its own observed associations

**Status: accepted by the owner, 29 December 2026.**

A better LD panel, or another completion option, changes only the imputed
associations of a release. Under Decision 3 the Observed-Only Store was deleted
when the completed one replaced it, so a new completion meant building it again
from the study files: 32 h for OGS-00014 and 33 h for OGS-00013, against 3.9 h
and 5.6 h for the completions themselves. The completed Store still holds
every observed association its source held (Decision 2 proves it before each
swap), and opengwasdb's `extract-observed` writes them out as an Observed-Only
release (opengwasdb ADR 0126).

1. **`pixi run recomplete <id>` completes a published Dense or Hybrid release
   again** (`ogstores.recomplete`). It extracts the live Store's observed
   associations, proves them against the live Store with the Observed-View
   Check, runs the recipe's completion phase on them, and publishes the result.
   Only the engine's commands know the layout; the route is one for both.
2. **The live release serves throughout.** All of it runs under
   `work/recompletion/`, a private Artifact Root inside the release. Unlike a
   forced rebuild, no Observed-Only release is published in between, so the
   imputed associations are never withdrawn.
3. **The replaced completed Store is archived, not deleted.** Decision 3
   deletes a Store whose every association its replacement holds. That is not
   true here: the replaced imputed associations are gone from the new Store, so
   the archive is the rollback. The extracted Observed-Only copy, which the new
   Store does contain, is deleted.
4. **The recipe declares a new `release_revision`**, as for any rebuild (ADR
   0045, amendment of 17 December 2026). The extracted release takes the build
   phase's new id and the completed release its `-completed` one.
5. **The published build record stays, and its `--release-id` may differ.** The
   observed data are the ones that build wrote, so its record is still their
   evidence. The Validation Record's `recompletion` block names the id the
   build ran under and the id the extraction took. `published_store_changes`
   accepts exactly that pair, and compares every other token as before.
6. **The observed data must be the recipe's.** The route refuses a recipe whose
   build steps or membership differ from the published records in anything but
   that id. A change to the observed data is a rebuild.

**Variants no Analysis observed are dropped.** Completion adds panel variants,
and a build can keep a variant with no association. A completed Store does not
say which of its empty variants were which, so the extraction drops them all,
and the new panel adds back those it holds. No association is lost.

**A Hybrid's imputed associations are not exactly a rebuild's.** Its first
completion moved observed Overflow associations on panel variants into the Dense
Component after fitting. The extraction leaves them there, so the next fit uses
them as tags. On OGS-00032, same panel and options, every observed association
was unchanged, 73% of the imputed Z moved (correlation 0.995 with the live
ones), and none moved in an LD block where the Analysis has no such tag. On the
same 1.5 million hidden associations (16 Analyses, 40 blocks) both ways achieve
the same r2: 0.906 without the tags and 0.907 with them scattered, 0.840 and
0.840 in contiguous runs. A Dense release has no Overflow and is unaffected.

**Not covered.** A Ragged release is rebuilt. A release changed after its
completion, by an Increment (ADR 0045), a correction or a rewrite (ADR 0043),
is refused, because its records hold a history this route would drop.

## Amendment: the observed data may be built again from source in the same private root (opengwas/opengwasdb#367)

**Status: proposed.** The owner approved rebuilding and publishing OGS-00032 and OGS-00033 on 30 December 2026;
this route is how those rebuilds are made. The route itself has not been put to the owner.

A repair to a source reader changes the observed associations, so the amendment
for stores#665 cannot stand for it. A forced release can, but it publishes the
Observed-Only Store before completing it, so readers lose every imputed
association for as long as completion takes, and what is published is seen only
afterwards.

1. **`pixi run recomplete <id> --from-source`** runs the recipe's planned build
   phase in the private root in place of the extraction. The rest is that
   amendment's: the completion phase, the checks, the swap and the archive.
   The live completed release serves until the swap.
2. **`--hold` stops before publishing**, once every record and the new Store's
   identity have been held to the plan, and prints where the Store is. It can
   then be compared with the live one. The same command without `--hold`
   publishes exactly that Store, and is refused if the rows or the recorded
   corrections have changed since: the build read the old ones.
3. **Both phases' records are replaced**, the build phase's register record
   with them, and the replaced ones go to the archive. That register record
   names no published Store: the Observed-Only one never was. The build
   manifest and the Admission record move beside the published Store, and the
   replaced Admission record goes to the archive too. Whatever finishes the
   publication moves them, so `release --recover-publication` does after a
   run killed at the swap. A publication of another release leaves a held
   rebuild's files where they are.
4. **The `recompletion` block says `rebuilt_from_source: true`**, and its
   `build_release_id` is its `observed_release_id`.
5. **A release changed since its completion can be rebuilt**, by an Increment
   or an effect-scale correction. As for a forced release (ADR 0045 §1), its
   rows have every published Increment folded in, and the new records start
   without them. It is refused unless every recorded effect-scale correction
   is in the rows, and the new Validation Record keeps
   `effect_scale_corrections`. A correction the rows apply for the first time
   is recorded in `corrections/built-in.json`, in that list's shape, and the
   publication adds it. The block's `rebuilt_releases` says how many
   Increments each rebuilt release holds, which places a later correction
   among them. A rewritten release is still refused.
6. **It refuses what else the extraction route refuses**, except a recipe that
   describes other observed data. It also refuses a build that reads a carried Column Map or recorded
   regions, which it does not stage, and a recipe with no `release_revision`,
   or with rows changed since the revision it names was published.
