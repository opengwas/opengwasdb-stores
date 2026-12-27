# Increment correction rehearsal

This is the contract for the `corrections` key in an Increment Bundle's `increment.yaml`
and for its only reader, `ogstores.correction`. It is the first slice of
[#626](https://github.com/opengwas/opengwasdb-stores/issues/626), under
[ADR 0045](../adr/0045-increment-bundles-add-and-remove-analyses-under-one-store-id.md)'s
amendment of 17 December 2026 and its section "Reconciled for #626's first slice". The
fields are defined in [`docs/release-metadata-schema.md`](../release-metadata-schema.md),
in the sections [`increment.yaml`](../release-metadata-schema.md#incrementyaml) and
[Increment Bundles](../release-metadata-schema.md#increment-bundles). The words come
from [CONTEXT.md](../../CONTEXT.md).

## Scope

- **What it does.** A same-ID correction is checked and folded in memory only, on
  synthetic or reviewed bundle files.
- **What it returns.** `correction.rehearse(bundle, n, reviewed_sample_size_exclusions=…)`
  returns the bundle files that increment `n` would fold into. It writes nothing.
  `correction.errors` lists every reason it refuses.
- **What still refuses.** Every route refuses an increment with a `corrections` key,
  whatever the key's value. That covers `increment.check` and therefore `bundle-check`,
  `amendment.increment_changes`, and the increment route's plan, stage and publication. It
  also covers `increment.fold`, and `emit --increment --from`, which refuses a rendered
  `increment.yaml` with the key and writes nothing. No publication module imports
  `ogstores.correction`.
- **How a correction is published.** Not through an Increment Bundle. The owner accepts a
  release staged beside the Store, and `pixi run publish-correction` reviews it physically
  through the engine's Analysis map and publishes it (#626, #619). See the release
  workflow's *Publishing an accepted same-ID correction*.

## The declaration

- **The keys.** Each entry is exactly `{analysis_id, outcome, reason}`.
  - `analysis_id` is a non-empty string, read as written.
  - `outcome` is `imputation_corrected` or `study_count_n_excluded`. The third outcome,
    `effect_scale_corrected`, refuses here with its own reason: an effect-scale correction is
    its own release, which `opengwasdb rescale-effects` makes and `publish-correction`
    publishes (ADR 0046 §10). Its scale columns stay columns no Increment's correction changes.
  - Each id is declared once.
  - A key written twice, `corrections` itself or one inside an entry, refuses as the file is
    read, before YAML keeps only the last. Keys are counted as SafeLoader constructs them. A
    key repeated inside a merged mapping (`<<`), written both merged and directly, or written in
    any form SafeLoader constructs as the plain key (`!!value`, `? !!str {=: outcome}`), refuses
    too. Every other key is read as before, merges included.
  - `increment.content_sha256` reads the declaration the same way. It refuses a declaration it
    cannot read, rather than digest the failure, and an increment with no `increment.yaml`, as
    the rehearsal and acceptance already do.
- **Nothing else in the increment.** An increment that declares a correction carries only
  its declared replacements: no ordinary add, no undeclared replace and no drop.
- **The study-count outcome.**
  - **Lookup.** The reviewed reason is looked up in the generator's
    `release_policy.sample_size_column_exclusions` table. The key is the row's
    `source_analysis_id`, or its `analysis_id` when that is blank.
  - **The reason must match.** The declaration's `reason` and the replacement row's
    `sample_size_column_exclusion_reason` must both equal the reviewed reason.
  - **No overwriting.** A row that already carries a different reason, such as one of the
    reviewed fraction exclusions, is refused.
  - **No column, no correction.** A bundle without that column is refused. The operator
    must regenerate it from its reviewed inputs.

## What the rehearsal checks

- **The right to replace.**
  - Only an admitted Analysis is replaced, under its own id.
  - There is no re-admission and no new id.
  - A removal stays ADR 0045 §2's drop.
- **Changes the correction may not make.**
  - The headline sample size is kept.
  - A change to the source, the Trait, the selection or the target identity points to a
    new Store ID.
  - Any other changed column is refused.
- **The sidecars.**
  - A replacement brings its own row in every sidecar that held one, and none for another
    Analysis.
  - A one-row-per-Analysis sidecar holds one row per Analysis.
  - An active replacement carries no exclusion.
  - The `source_analysis_id` must agree with the manifest, or with the predecessor's record
    in any sidecar.
- **The history.**
  - Each published increment's active rows still match its own sidecar evidence.
  - A declaration supersedes an earlier row only through its actual replacement row, and
    only when that row is the same underlying Analysis as the predecessor's retained
    evidence.
  - A withdrawn correction is kept as history. Its declaration is still checked. The ids it
    declares and its rows carry are spared only the collision check, so a later increment,
    even a correction of the same id, can still be rehearsed. It is never rehearsed itself,
    and it replaces and supersedes nothing. An undeclared row of it whose id the bundle
    holds still refuses.
  - A withdrawn mixture's ordinary new add stays free after a later published ordinary
    increment admits that id. The rehearsal proves the admission: the later increment
    declares no correction, and the bundle's one row for the id is that increment's row. An
    id held at withdrawal, or held through a later correction or an unverified row, still
    refuses.
- **The same bytes throughout.**
  - The bundle is read again from its files, so eligibility, the checks and the fold all
    judge the same bytes.
  - If those bytes change during the rehearsal, it refuses.
- **The folded outcome.**
  - The fold splits its tables only at physical TSV records, the ones
    `bundle.read_sidecar_rows` reads. A line separator such as U+2028 inside a field
    therefore stays in its row.
  - Every folded table is read back with the strict reader.
  - Every retained and corrected id has exactly one active row, and no active id has an
    exclusion row.
  - Given the reviewed mapping, every active opt-out of per-variant N is a reviewed one.

## Out of scope

- **Publication.** Acceptance bound to the parent and intermediate fingerprints, the proof
  scope and the accepted warnings is not part of this slice. Neither is the splice report's
  `replaced` set, the immutable predecessor, the Release Erratum, the Validation Record or
  manual recovery. All of these are #626's later stage, after #627's identity guards.
- **The physical proof.** The observation, cell, completion and zero-fill checks are
  [opengwas/opengwasdb#596](https://github.com/opengwas/opengwasdb/issues/596)'s.
- **The real inputs.** The real reviewed inputs and OGS-00011's 15 IDs are #618's.
- **Unchanged rules.** The ordinary increment's rules, its opt-out rules and its exact
  header matching are unchanged.
  - A bundle regenerated with a new column does not yet rehearse against older increments
    recorded under the old header.
  - That header migration waits until #618 needs it.
