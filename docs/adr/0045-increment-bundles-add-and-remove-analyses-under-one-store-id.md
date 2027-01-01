# Increment Bundles add Analyses to and remove them from a published Hybrid under its Store id

## Status

**Extended to Dense Stores on 29 December 2026** (see
[the amendment below](#amendment-29-december-2026-a-dense-store-takes-an-increment)). Where this ADR
says a Hybrid, a Reference-Completed Dense Store of format 0.4.0 now takes an Increment too.

Accepted. Issue [#546](https://github.com/opengwas/opengwasdb-stores/issues/546) implements the
Increment Bundle, its contract in `bundle-check`, the emit's increment mode, the source-record
attestation and the amendment check. [#560](https://github.com/opengwas/opengwasdb-stores/issues/560)
implements the route that publishes an increment (§6). OGS-00011's first increment,
[#561](https://github.com/opengwas/opengwasdb-stores/issues/561), is the first to use both. This
is the registry half of epic [opengwas/opengwasdb#508](https://github.com/opengwas/opengwasdb/issues/508).
The engine half is opengwasdb ADR 0112, *Splice: Analyses enter and leave a published Hybrid
Store Release by building small and splicing* (opengwasdb#520).

Where each decision comes from:

- **The owner's rulings**, made by Gibran Hemani (`explodecomputer`) on 28 Nov 2026 and recorded
  on [opengwas/opengwasdb#508](https://github.com/opengwas/opengwasdb/issues/508) ("Owner's
  rulings, 28 Nov 2026"), marked *(owner)*:
  - **Ruling 2, identity.** Keep the Store id, so every kept `OGS-00011:<analysis_id>` resolves.
    Each increment is a new Store Release, with a new `release_id` and a lineage list in the
    manifest. The previous release moves to `replaced/<UTC>/`. A defect removal is also a
    Release Erratum (ADR 0005). ADR 0004 is amended, not superseded.
  - **Ruling 1.** The route is built against format 0.3.0, the production serving default. The
    engine's splice also takes a 0.3.1 collision-bearing Hybrid and a native 0.4.0 one (ADR 0112
    §9, §11). §6 states which the route takes under the active format; the serving default stays
    0.3.0 until the format transition is coordinated.
  - **Ruling 6.** The first increment adds the studies #557 moves into `hybrid__European`, each
    admitted or refused at resolution with ancestry evidence. GCST90132314 is checked by name.
- **The orchestrator's rulings on this ADR's first review** (28 Nov 2026, in the orchestration
  of #508), marked *(ruling, review 1)*:
  - a warning the replaced Validation Record did not carry refuses, unless the owner accepted
    it by its text;
  - owner acceptance is bound to the reviewed ids and to the bytes of the Increment Bundle;
  - an attested `--source-record`, accepted by the owner, is the only anchor for a fact SOURCE
    did not record;
  - the parent is checked by ADR 0112's content fingerprint, under a lock held only from that
    check to the end of publication;
  - `validate` runs once, inside the splice;
  - the engine supplies `info` provenance, the splice's verdict and counts, and the LD-panel
    digest command (#521, #522).
- **This ADR**, marked *(this ADR)*. Everything else here is this ADR's decision.

What this ADR changes in other documents:

- [ADR 0004](0004-store-release-identity.md), [ADR 0039](0039-analysis-catalog.md) and
  [ADR 0044](0044-missing-post-steps-are-added-to-a-published-store-in-place.md) each gain an
  amendment that points here.
- CONTEXT.md gains **Increment Bundle** and **Splice**. **Release Bundle**, **Release
  Manifest**, **Store Release**, **Release Lineage** and **Release Erratum** change to match.
- `docs/release-metadata-schema.md` documents `increment.yaml`, `source-record.json` and the
  Validation Record's `increments` list.

## Context

A published Store's membership is fixed. Before this ADR the registry could change it only by
rebuilding the Store, or by #478's one-off exception. Under that exception OGS-00011 was
re-emitted over its accepted bundle (3,169 → 3,245 Analyses), and its Release Status went from
`validated` back to `candidate`, a move `bundle.LEGAL_STATUS_TRANSITIONS`
(`src/ogstores/bundle.py:52`) does not allow.

`opengwasdb splice-release` (ADR 0112) is the third way. It takes a published
Reference-Completed Hybrid, SOURCE, and writes a new release that drops the named Analyses and
adds those of an **Increment**. An Increment is a small Hybrid holding the Analyses to add,
built with `build-hybrid --increment-of SOURCE` and completed against SOURCE's panel. A
drop-only splice has no Increment. Each splice appends an entry to the manifest's
`provenance.lineage`. That entry names SOURCE by `source_release_id` and by
`source_fingerprint`, a content digest. The new release stays in its parent's format series: 0.3.0, or 0.3.1 when it carries a
collision record, and a native 0.4.0 parent stays 0.4.0 (ADR 0112 §9, §11).
The splice never writes in place: moving the previous release aside, and deciding whether the
new one may publish, are the registry's jobs.

What the registry holds today, which this design rests on:

- **The Release Manifest is the catalog's membership.** The Analysis Catalog takes a validated
  bundle's admitted `analyses.tsv` rows as its Analyses (`src/analysis_catalog/policy.py:142`).
  It refuses the whole Store when their count differs from `observed.n_analyses`
  (`policy.py:145`). An edit to the manifest that keeps the count, such as swapping one row
  for another, goes unnoticed. `stores.tsv`'s `n_analyses` is the same count, taken from the
  same rows (`src/ogstores/index.py:223`).
- **The catalog's version covers every bundle file.** `publish.compute_version` hashes every
  file in every bundle directory (`src/analysis_catalog/publish.py:95`, `:132`). A file that
  changes no membership still gives a new catalog version.
- **Two sidecars are tied to `analyses.tsv` row for row.** `sidecars/quality_checks.tsv` must
  name each `analyses.tsv` Analysis once, in the same order, and agree on which are excluded.
  `sidecars/exclusions.tsv` must give the same reasons (`bundle.py:1796`, `:1784`).
- **The published membership is two files.** `amendment._membership_changes`
  (`src/ogstores/amendment.py`) checks the derived build manifest the bundle makes now against
  `<root>/<id>/work/analyses.tsv`, byte for byte. It checks the excluded ids against
  `work/analyses.exclusions.json`. The Snakefile treats the bundle's `analyses.tsv` as unchanged
  only when it would materialise to both files as they are on disk
  (`workflow/Snakefile:354`, `manifest.build_manifest_is_current`).
- **An unforced run never rebuilds a published Store.** `run.refuse_rebuilding_published_releases`
  (`src/ogstores/run.py:1121`) refuses one.
- **The emit replaces a whole bundle, and only a candidate** (`emit.py:242`). A re-emit
  re-resolves every row: at #478, 2,378 kept Analyses changed under the newer resolver.
  Without `renameat2`'s exchange, the emit falls back to two renames, and a crash between
  them leaves no bundle at the path (`emit.py:_replace`).
- **The registry sees a Store only through `opengwasdb info --format json`** (ADR 0023).
  #521 makes `info` print `provenance` (and so the lineage) and `n_analyses`. With
  `--fingerprint`, it also prints the release's fingerprint (ADR 0112 §12).
- **An in-place addition keeps the `release_id`.** OGS-00011's post additions kept
  `1459d7e2-48de-486a-ad7a-e6dc8d26f935` although they rewrote Rho, Clumps and the hit counts
  (`stores/OGS-00011/validation.yaml`). The fingerprint is what tells two such states apart.

## Decision

### 1. Identity: the amendment to ADR 0004 *(owner: ruling 2; the conditions: this ADR)*

**A Store id names a sequence of Store Releases.** Each is identified by `(store_id,
release_id)`, and all of them are built from the Store's one Release Bundle. Each release after
the first is spliced from the one before. A kept Analysis keeps its public id,
`<store_id>:<analysis_id>`. Its `analysis_index` is release-scoped (ADR 0112 §2), as the
registry's derived manifest already makes it (ADR 0025).

**A membership change keeps the Store id** when all of the following hold:

1. The bundle is a Reference-Completed Hybrid that completes its own Store (`layout: hybrid`,
   `completion_state: reference_completed`, no `derived_from`). That is the splice's scope:
   OGS-00011, OGS-00032 and OGS-00033.
2. The change is declared in an Increment Bundle that the owner has accepted (§2).
3. It changes no kept Analysis's row and no Build Recipe input. `build.yaml` is unchanged. An
   added Analysis is resolved under the bundle's own release config and resolver settings
   (§3), and built under the release's pins (ADR 0112 §3). *Amended 27 December 2026 (see
   [the amendment below](#amendment-27-december-2026-an-increment-may-be-resolved-by-another-engine-build)):*
   the settings must match exactly, but the engine build that resolves may differ from the
   bundle's, where a reviewed comparison shows that the resolution rules agree.
4. It is published through the increment route (§6), which splices.

Two kinds of change qualify:

- **An increment** adds Analyses, and may also drop some.
- **A defect removal** only drops. It is also a **Release Erratum** (ADR 0005). Its Increment
  Bundle carries an `erratum` block, which is part of what the owner accepts.

**Each of the following still needs a new Store id**, as ADR 0004 said before:

- a change to the Build Recipe, or to anything ADR 0112 §3 pins: Variant Reference, reference
  panel, LD panel, encoding, assemblies, rsID policy, EAF-orientation settings,
  `format_version`;
- a change to a kept Analysis's row, including re-resolving kept rows under a newer resolver
  (the re-emit);
- a change to the release config's selection policy: thresholds, Quality Checks, the Store
  Composition Rule;
- any membership change to a Dense, Ragged or Observed-Only Hybrid bundle, which the engine
  does not splice. *Amended 29 December 2026:* a Reference-Completed Dense bundle of format 0.4.0
  is spliced. An Observed-Only or 0.3-series Dense one still is not.

`--config force=1` keeps its meaning. It rebuilds a release from its bundle as the bundle
stands, folded increments included, and the lineage starts again from that rebuild.

**How the registry shows the identity.** The `release_id` is the engine's, stamped fresh by each
splice; the registry never invents one. The registry's own ordinal is the Increment Bundle's
number. The lineage shows in three places:

- the Increment Bundle's `published` block;
- the Validation Record's `increments` list, one entry per published increment. The whole chain
  can be read from the current record alone (§7);
- `observed.release_id`.

### 2. The Increment Bundle *(this ADR; acceptance: ruling, review 1)*

An increment is declared in its own directory inside the Release Bundle. **It touches no other
bundle file until the route publishes it.**

```text
stores/<id>/increments/<nnnn>/
  increment.yaml        the declaration, its acceptance, its publication
  analyses.tsv          the rows it adds, in the bundle's exact columns (absent for a drop-only increment)
  sidecars/*.tsv        their per-Analysis evidence, each with the bundle's sidecar header
  source-record.json    the owner-attested facts SOURCE did not record (§6)
```

```yaml
increment: 1                    # the directory's number; numbered from 1 with no gaps
store_id: OGS-00011
status: accepted                # candidate -> accepted -> published; candidate|accepted -> withdrawn
reason: "stores#557: GWAS Catalog studies re-pooled into hybrid__European"
created_at: '2026-11-29T…Z'
generator: {version: …, commands: […]}   # an increment that adds
source_snapshot: {…}                     # an increment that adds, as in release.yaml
require_added: [GCST90132314]   # ids the emit and the route refuse to go without (ruling 6)
drops: []                       # each {analysis_id, reason, defect}
erratum: null                   # {issue, text}; required when a drop is a defect
acceptance:                     # the owner's, bound to these bytes
  accepted_by: Gibran Hemani
  accepted_at: '2026-11-29T…Z'
  reviewed_analysis_ids: [GCST004131, …]   # every id it adds, refuses or drops
  content_sha256: …             # of the Increment Bundle, as defined below
accepted_warnings: []           # each {message, accepted_by, accepted_at}: §6 step 4
published: null                 # written only by the route (§6, §7)
```

**The rows it adds.** These are the increment's `analyses.tsv` rows, in the bundle's columns and
column order. `analysis_index` runs `0..k-1` within the increment.

- An admitted row is an added Analysis.
- An excluded row (`exclude_from_build=true`, with an `inclusion_reason`) is a candidate refused
  at resolution. It joins the bundle as an audit row, with its evidence, which is how ruling 6's
  "each admitted or refused at resolution" is recorded.

**Drops.** A dropped Analysis is never deleted (ADR 0025). At publication its row's
`exclude_from_build` becomes `true`, and its `inclusion_reason` becomes
`excluded: removed_in_increment_<nnnn>: <reason>`. A later increment may drop an Analysis an
earlier increment added.

**Acceptance is bound to bytes** *(ruling, review 1)*. An increment becomes `accepted` only with
an `acceptance` block naming:

- who accepted it, and when;
- `reviewed_analysis_ids`: the ids the owner reviewed;
- `content_sha256`.

The reviewed ids must be exactly the increment's rows' ids plus its drops' ids. For #561 that
is the list in #557's joiners table, each id admitted or refused at resolution.

`content_sha256` is the sha256 of a listing, sorted by path, of `<sha256>  <relative path>` for
every file in the increment directory except `increment.yaml`. The listing has one more line,
`<sha256>  increment.yaml#declaration`, holding the sha256 of `increment.yaml` itself in
canonical JSON, without `status`, `acceptance`, `accepted_warnings` and `published`. A symbolic
link refuses. Any change to the bytes after acceptance, such as an edited row, a sidecar, the
attestation or a drop, breaks the digest, and `bundle-check` refuses the increment until it is
accepted again.

**Status belongs to the increment; the bundle's Release Status stays `validated`.** A bundle has
at most one open increment (`candidate` or `accepted`), so the parent of a splice is never
ambiguous. Increment `n+1` is emitted only once `n` is `published` or `withdrawn`. The bundle
never goes back to `candidate`, unlike #478.

**The fold, at publication.** Publishing increment `n` folds it into the bundle. Only the route
does this (§6). Folding changes these files and nothing else:

- `analyses.tsv`: the increment's rows are appended, with `analysis_index` continuing the
  bundle's. The two exclusion columns of each declared drop are set.
- each `sidecars/*.tsv` keyed by `analysis_id`: the increment's rows are appended. Each drop's
  exclusion columns are set in `quality_checks.tsv`, and its row is appended to
  `exclusions.tsv`. A sidecar whose header differs from the bundle's is refused.
  `source_readiness.tsv` is not folded. It records an inventory snapshot's readiness and
  duplicate groups, not evidence about one Analysis, so it stays in the increment's directory;
- `summary.yaml`, which is regenerated;
- `increment.yaml`, which becomes `published` with its `published` block.

The same publication writes `validation.yaml` (§7). It also writes the derived
`work/analyses.tsv` and `work/analyses.exclusions.json` under the Artifact Root, both
materialised from the folded bundle. Those two files are not bundle files. Release notes are
not part of the fold: an erratum is in the accepted `increment.yaml`, and the publication copies
it into the Validation Record's `increments` entry.

**The fold keeps the order the splice gives.** After the fold, the derived build manifest holds
the kept Analyses in their old order, then the added ones in the increment's order. That is ADR
0109 §2's `analysis_map`. So a `--config force=1` rebuild of an add-only lineage orders its
Analyses as the spliced release does.

**A replace, and re-admitting an existing audit row, are refused for now.** Either would put
one `analysis_id` on two `analyses.tsv` rows. Every per-id reader assumes one row per id:
`_exclusion_reasons`, the quality-checks pairing, `amendment._manifest_rows`, and the
resolver's per-Analysis filename. #561 needs neither: GCST008970 was never an OGS-00011 member
(ADR 0112, Context). The engine already supports a replace in one splice, so the bundle can
admit one once those readers are audited.

### 3. Emitting an increment: rows are added, existing rows are never re-rendered *(this ADR)*

Manifest Generation's increment mode writes only `increments/<nnnn>/`.

- **The bundle's own release config.** `generate-candidate <id> --increment` refuses a
  `--config` other than the one the bundle's recorded generate-candidate command names, and a
  config whose composed resolver settings digest differs from the one the bundle's own
  resolution receipt records. *Since 27 December 2026 that digest holds the settings only,
  and the build is compared on its own: see the amendment below.* Its frozen Source Inventory may be a new snapshot. Its work files
  go under `<work-root>/<id>/increment/`, so the bundle's receipt is never overwritten.
- **The roster** *(ruling, review 2)*. `--selection FILE` names exactly the Analyses to add,
  one per row, in an `analysis_id` or `accession` column, as #557's joiners table has them.
  Each listed id must be a ready row of the frozen inventory that the bundle and its
  increments have never held. An unknown, unready or held id refuses before anything is
  resolved. Only the listed Analyses are resolved and rendered. Rows already in the bundle,
  admitted or excluded, are neither resolved nor rendered again.
- **Resolution.** The listed Analyses are resolved under the locked engine, or under the
  resolver the bundle's own release config declares (clarified 5 Dec 2026, #557: see ADR
  0035's #557 note; the owner's Gate A ruling of 4 Dec 2026 kept OGS-00011's 0.3.0 resolution
  at opengwasdb 0.14.1). An increment's config is the bundle's own, so its resolver settings
  digest, which binds the declared resolver's identity, must still equal the bundle receipt's.
  *Superseded on 27 December 2026 by the amendment below: the settings digest no longer binds
  the resolver's identity, and the build may move under a reviewed comparison.*
  The increment
  records the resolver's `settings_digest`, `opengwasdb_version` and git hash, read from the
  verified receipt's `resolver` block. Where the resolver differs from the bundle's, the
  Validation Record's resolver-mismatch warning names both.
- **Render.** Quality Checks, the Assigned Ancestry check and the Store Composition Rule run per
  Analysis, as for any candidate.
- **Emit.** The increment is staged under `stores/.staging/`, held to the increment contract
  (§4) together with its bundle, and moved into `increments/<nnnn>/` as `candidate`, under the
  emit's per-id lock. It records the roster's path, sha256 and size in `selection`. The emit
  refuses:
  - rows that are not exactly the roster: an unlisted row, or a listed id that is neither
    admitted nor refused at resolution;
  - a bundle that is not `validated`, or not in §1's scope, by the contract's own eligibility
    predicate (`increment.eligibility_errors`);
  - a bundle with an open increment;
  - a `require_added` id that is not an admitted row;
  - a row whose `checksum` equals a bundle row's, which would be the same file under another id.
- **A drop-only increment** is written by `python3 -m manifest_generation.emit <id> --increment
  --drop ID=REASON [--defect --erratum-issue … --erratum-text …]`. Nothing is resolved.

The emit never writes over an increment past `candidate`. The bundle's own emit still refuses to
replace anything but a candidate. Acceptance is a human edit of `increment.yaml`: the owner sets
`status: accepted` and writes the `acceptance` block. `bundle-check` verifies it.

### 4. `bundle-check`: what the contract accepts *(this ADR)*

`bundle.check` applies the increment contract, so `pixi run bundle-check` and the emit both
enforce it. For each `increments/<nnnn>/`:

- **The declaration.**
  - Keys and types are valid, and `increment` equals the directory number. Numbers run from 1
    with no gaps.
  - `status` is in the vocabulary. Given the previous bundle (`bundle.check(...,
    previous_status=<Bundle>)`), each increment's transition is legal, and no increment has
    disappeared: one is withdrawn, never deleted.
  - `acceptance` is complete, and its `content_sha256` is the increment's, from `accepted` on.
  - `reviewed_analysis_ids` equals the increment's row ids plus its drop ids.
  - `published` is set exactly when `status: published`.
  - `erratum` is present when a drop is a defect.
  - At most one increment is open.
  - The bundle is in §1's scope.
- **The rows.**
  - The increment's `analyses.tsv` has the bundle's columns, in order.
  - It has at least one row. An increment that adds nothing carries no `analyses.tsv`.
  - It passes the bundle's Analysis checks: an admitted row must be buildable, and an excluded
    row needs an `inclusion_reason`. Every `exclude_from_build` is read by
    `manifest.classify_exclusion`, so a malformed flag refuses rather than reading as admitted.
  - Its ids are unique.
  - Until the increment is published, its ids are absent from the bundle and from earlier
    increments.
  - Each `require_added` id is an admitted row.
  - Each of its folded sidecars has the bundle's header, so it can fold.
  - When the bundle carries `quality_checks.tsv`, the increment carries one for its rows.
    When the bundle carries `exclusions.tsv` and the increment refuses rows, it carries one for
    them. Both agree with its rows as a bundle's do.
  - When the bundle carries `sidecars/ancestry.tsv`, every increment row has a row there, and
    no row's evidence is all blank.
- **The drops.** For an open increment, each drop names an Analysis admitted in the bundle,
  with a reason. A drop of an Analysis the same increment adds refuses.
- **The attestation.** `source-record.json` is present from `accepted` on, with every key §6
  names and a non-empty `attested_by`. `variant_reference_sha256` is a sha256,
  `reference_panel_sha256` is null or a sha256, and the policy, assembly and LD-panel digest are
  non-empty strings. `evidence` says where each attested value came from, one entry for each,
  and one for each Indexed Variant Subset.
- **A published increment is folded.**
  - Each of its rows appears in the bundle's `analyses.tsv`, in its order, after the rows of
    every earlier increment. Each is identical except for `analysis_index`, and except for the
    two exclusion columns of a row that a later published increment dropped.
  - Each of its drops is excluded with its `removed_in_increment_<nnnn>` reason.

### 5. The amendment check: a declared increment passes, an undeclared change refuses *(this ADR; ruling, review 1)*

**The published membership is still the pair of `work/` files.** Each publication rewrites
both, from the folded bundle. It records their sha256 in the increment's `published` block and
in the register record's `increments` entry. So the existing comparison holds for every route:
ADR 0037's own-id completion, ADR 0044's additions and a forced run. The comparison is the
derived manifest's bytes, and the excluded ids with their reasons: a hand-edited reason on an
already-excluded row refuses as "exclusion reason changed".

**While the lineage is live, the `work/` files must be the ones it recorded.** The lineage is
live while the register record of the release's last published phase carries an `increments`
list. Then `_membership_changes` requires the `work/` files to have the sha256 of that list's
last entry, and that entry to match the last published Increment Bundle's `published` block. A
file rewritten outside the route is refused, so the comparison never trusts a baseline no
publication wrote. A forced rebuild writes a register record with no `increments`, and the
baseline starts again from the files it materialised (§1). An `increments/` entry that cannot
be read refuses the comparison: an unreadable declaration is never an absent one.

- **An open increment passes.** It touches no file the check reads. Another route may publish
  while it is open; the parent check (§6) then refuses the stale splice.
- **The exclusion changes a published increment declared pass.** Its appended rows, its refused
  candidates and its drops all match the regenerated `work/` files. That includes a later
  increment's drop of an earlier increment's addition.
- **An undeclared change refuses.** A re-emit, a hand-added row, a hand-set exclusion, or a kept
  row's changed columns all make the bundle's derived files differ from `work/`. The refusal
  names the rows. It says that a membership change under this id is an Increment Bundle
  (ADR 0045), and that `--config force=1` rebuilds.

**`increment_changes(b, n, root)` is the route's check.** The route runs it after recovery, and
again before the marker. It refuses unless:

1. `published_store_changes(b)` is empty, so the bundle still plans the published Store;
2. increment `n` is the bundle's one open increment, and it is `accepted` with a valid digest;
3. folding `n` gives a bundle that passes `bundle.check`;
4. the folded bundle's derived files differ from the published `work/` files by exactly the
   increment's declaration. That means its admitted rows appended, its refused rows and its
   drops newly excluded, and nothing else;
5. given the splice's report: it lists `added` and `dropped`, even when empty, and they equal
   the declared sets exactly. Its `n_analyses_after` equals the folded manifest's row count.

The check is a pure function of the bundle, the increment, the published `work/` files and the
splice's report. It opens no Store (ADR 0023).

### 6. The route, for #560 *(this ADR; ruling, review 1)*

One entry point, on the shared lifecycle `staged_publication` (ADR 0043, ADR 0044):

```text
pixi run publish-increment <ID> [--increment N] [--dry-run] [--resolution-root DIR]
```

*Amended (#643, F2 review, 27 Dec 2026).* The task runs Manifest Generation's gate
(`manifest_generation.render_gate`, which `pixi run release` runs too) before this route. It refuses an accepted Increment whose
rows no longer carry the reviewed decisions now in force, the check `emit` and `bundle-check` run,
before anything is written, on a first run or a staged retry; a decision made after acceptance
changes no accepted byte, so neither the acceptance digest nor the splice plan can see it. A
pending publication marker or a published Increment is handed over unchecked, so a swapped Store
still finishes. The gate then runs `ogstores.publish_increment` with the same arguments; neither
side imports the other (ADR 0035).

1. **Recovery first.** Under the release's run lock, a pending marker for the Store is finished
   before anything else is read. The amendment check, and `increment_changes`, come after it.
   `release._run` today checks amendments before recovery, so the route orders them itself.
   Then the lock is released.
2. **Preflight**, before anything is written:
   - the usual refusals: Release Status, leftovers (`refuse_leftovers`), the locked runtime, and
     the serving-root guard on the explicit `--artifact-root` and `--registry-root` (the staged
     roots, never the configured serving roots);
   - **the published Store's `info` format is one the active runtime writes** (engine ADR 0112).
     `runtime.REQUIRED_FORMAT_VERSION` is the active format, 0.3.0 until the format transition is
     coordinated. A 0.3.0 or 0.3.1 parent takes the 0.3-series route (a collision-bearing add
     publishes 0.3.1, ADR 0112 §9). A 0.4.0 parent takes the native CPRA route only when the
     active format is 0.4.0, and the preflight refuses a mismatch before it plans anything. The
     default stays 0.3.0 and the release guard is unchanged;
   - **a 0.4.0 Increment pins its CPRA inputs.** The splice and the Increment's build and
     completion take `build.yaml`'s declared Byte Genome and dbSNP pins
     (`bundle.declared_reference_pins`), and `source-record.json` attests the same bytes. The
     staged candidate's `cpra_reference_inputs` must equal the accepted pins at publication.
     A 0.3-series plan that declares CPRA inputs is refused;
   - `increment_changes` holds;
   - `source-record.json` is accepted with the increment.
3. **The steps run under the private Increment lease, without the ordinary release lock**, each
   through `run.execute_step`, with records
   `records/increment-<nnnn>-{build,complete,observed-view-check,splice}.json`. Each record is
   held to its planned argv, and the splice runs `--plan` first.
   - The Increment builds from `work/increments/<nnnn>/analyses.tsv`, the increment's
     materialised manifest.
   - The Increment, its completion and its check are planned only when a row is *admitted*
     (`Increment.admits_rows`). A drop-only increment, and a drop whose Add rows are all
     excluded audit rows, plan the splice alone. Planning and publication select their steps by
     this one predicate, so publication never requires a record the plan did not make.
   - The splice's destination is `store.opengwasdb.partial`. Its `--source-record` is the
     increment's `source-record.json`, and its `--ld-store` pairs are `build.yaml`'s
     `post.ld_stores`.

   The run takes 7–11 h (ADR 0112 §10). **Two locks, two jobs.** The ordinary release lock
   (`ReleaseLocks`) is *not* held while the engine works, so unrelated releases run. A private
   Increment lease protects this Store's private paths for the whole invocation, and the Step
   supervisor inherits it through process-group teardown, so a killed parent cannot free it
   while the engine still writes. The ordinary staged release uses the same private lease and
   refuses while an Increment holds it. Publication takes the ordinary release lock again
   (step 5). The fingerprint is what makes the unlocked window safe. The stage receipt binds
   the accepted Bundle digest, the digest of every Step Record the Stage left (the splice plan and
   the splice, and the build, completion and Observed-View check of an Add), the candidate
   fingerprint and the parent generation, so a restart after a completed stage reuses it exactly.
   The prepared payload and the publication marker carry the same digests, so recovery refuses
   evidence replaced after the Stage, and the Observed-View Check record must still show
   `passed: true` on its stdout (`register.require_passing_observed_view_check`). Every record's
   `argv` must be a list of text tokens before it is compared.
4. **The verdict.**
   - `increment_changes` item 5 holds on the splice's report.
   - Every `require_added` id is in its `added` and admitted in the fold. That is ruling 6's
     GCST90132314.
   - **The validation is the splice's verdict.** The splice prints `validate --format json`'s
     verdict, run with the `--ld-store` pairs, and the route runs no second `validate`
     (ADR 0112 §9, §12).
   - An error refuses. A warning carried unchanged from the replaced Validation Record is
     accepted, by exact message (ADR 0043, amended 25 Nov).
   - **Any other warning refuses**, unless `increment.yaml`'s `accepted_warnings` records the
     owner's acceptance of that exact message. The verdict carries strings, not ids, so no
     warning is attributed to added Analyses by parsing. Adding an accepted warning is a
     human edit outside the digest, made after a refused run.
5. **The parent-release check, under the lock from here to the end of publication.** The route
   takes the release's run lock again and finishes any pending marker. It then refuses unless
   all three of these hold:
   - the published Store's `release_id` equals the staged release's
     `lineage[-1].source_release_id`;
   - the published Store's fingerprint (`info --fingerprint`) equals the staged release's
     `source_fingerprint` (`info` on the staged release, ADR 0112 §9). An ADR 0044 addition
     published meanwhile keeps the `release_id` but changes the fingerprint;
   - **every Step Record is the plan's step.** Each record's argv equals the plan's exactly, bar
     the engine executable the Step verified, and each record names the splice's engine. *(Amended
     1 January 2027, [below](#amendment-1-january-2027-a-reviewed-build-and-completion-may-be-kept-for-a-later-splicing-engine):
     a reviewed build or completion may name an earlier engine.)* The
     comparison is not `register.check_argv_drift`: that owner rewrites `.partial` in every
     executed token, so a changed canonical input such as `--increment-of` spelt as its
     `.partial` alias would pass. The plan already names the private destination itself. A
     record that still names this parent and destination but runs another membership change
     refuses. This runs on every path into publication, a restart after a completed stage and a
     prepared-payload retry included;
   - **the published Store directory and its register record are unchanged since the splice
     step's `start_time`**, by ADR 0043's rule. This is the registry's own check, and it covers
     what the fingerprint does not hash: the fingerprint lists every file's size but hashes only
     the metadata files' content, so a same-size rewrite of a data shard passes it.

   The operator then re-runs the splice against the new published release.
6. **Publication, crash-safe** *(ruling, review 1)*. The marker is written, then
   `register.complete_publication` carries it out. The marker gains:
   - the staged bundle directory, `stores/.staging/<id>.increment-<nnnn>/`: the whole folded
     bundle, `validation.yaml` and a regenerated `summary.yaml` included
     (`index.write_bundle_summary` on the staged bundle, before it is hashed). It is held to
     `bundle.check` before the marker;
   - **for every bundle file and both `work/` files, the sha256 before and after.** These are
     durable, so a replay can tell for each file whether it is old (write it), new (done) or
     neither (stuck: refuse and keep the marker);
   - the old `work/` files' archive path, under `replaced/<UTC>/work/`.

   The bundle is replaced as a whole directory, by `renameat2(RENAME_EXCHANGE)` only. A
   filesystem that cannot exchange is refused before the marker, never sent through the emit's
   two-rename fallback. The swap code is the stdlib-only `ogstores.directory_exchange`, shared by
   the emit and the route (ADR 0035's boundary allows that one module). The order
   is:
   1. the Store swap and archive, as now;
   2. the bundle exchange;
   3. the two `work/` files;
   4. the register record;
   5. the marker removed, last.

   Recovery replays from the marker, under the lock, before anything else. A bundle or `work/`
   file whose sha256 is neither the old nor the new one refuses. **Each boundary has a fault
   test**: after the marker, after the Store swap, after the bundle exchange, after each
   `work/` file, after the register record. Each goes in the release-faults suites, with the
   refusals.
7. **Snakemake settling.** The new `work/` files are newer than `records/build.json`. By mtime,
   Snakemake would schedule the build, and the unforced run would be refused. So the Snakefile
   makes the manifest→build edge `ancient` for a release whose last publication is an
   increment, and whose `work/` files have the sha256 that increment recorded. A forced run is
   never settled.
8. **The Increment's Stores**, under `<root>/<id>/increments/<nnnn>/`, are removed after
   publication, as a replaced Observed-Only Store is (ADR 0037). Their records stay in
   `records/`.

**The attestation, `source-record.json`** *(ruling, review 1)*. `python3 -m ogstores.source_record
<id> --increment N --attested-by NAME --variant-reference-sha256 HEX --ld-panel-digest DIGEST`
writes it into an open increment. It reads the published release's records:

- `rsid_conflict_policy`: `records/build.json` argv `--on-rsid-conflict`. It must equal
  `validation.yaml`'s `observed.rsid_conflicts.policy` (OGS-00011: `drop` and `drop`);
- `source_assembly`: the **effective** assembly of every admitted row of `work/analyses.tsv`.
  That is the row's `source_assembly` where the column exists, and otherwise the build's
  `--source-assembly`. One assembly for every row is required, consistent with each row's
  `source_genome_build`. A default flag alone is never taken as a per-row record;
- `reference_panel_sha256`: explicitly `null` when the build took no `--reference-panel`, as
  for OGS-00011. A build that took one is refused until a digest is attested;
- `indexed_subsets`: each `completion-indexed-subset-<name>.json`'s `--variant-list` and
  `--overflow-only`;
- `variant_reference_sha256` and `ld_panel_digest`: **the owner's attested values**, given on
  the command line. The LD panel's comes from `opengwasdb ld-panel-digest PATH --ancestry …`
  (#522). A path, an mtime or a digest taken now is not proof of what the build read, so the
  writer never computes these itself. It records the recorded paths beside them;
- `attested_by`, and `evidence`: for each key, the record and field it was read from, or "owner
  attestation".

It refuses without `--attested-by`, when a record is missing, when the policies disagree, and
when rows' assemblies differ. The file is inside the increment, so the owner's acceptance digest
binds it.

### 7. What is recorded *(owner: ruling 2's lineage; the fields: this ADR)*

**The Validation Record** is a republication (`staged_publication.republication`). Every block
the replaced record had is carried (`acceptance`, `rewrite`, `post_additions`), and this run
changes the following:

- `status`, `checks`, `warnings` and `errors` are the splice's verdict (§6 step 4).
- `build_environment` names the splice's engine. Its `engines` list adds the increment steps.
- `observed`:
  - `release_id` comes from `info`, `format_version` from `info`, and `store_bytes` from a stat;
  - `n_analyses` is `info`'s, which must equal the splice's `n_analyses_after` and the folded
    manifest's admitted count;
  - `n_variants` is the splice's `n_variants_after`;
  - `n_associations`, `n_top_hits`, `n_loci_5e8` and `n_unclumped_5e8` are the splice's
    post-step counts (ADR 0112 §12);
  - `has_hm3`, `has_rho` and `has_clumps` are carried, because the splice rewrites every
    structure SOURCE has;
  - `validate_status` and `completion_state` are set as usual.
- **`build_elapsed_s` is the sum of this release's own steps:** the Increment's build, its
  completion, its Observed-View Check and the splice. It is not cumulative (ADR 0112 §9). The
  previous release's cost is one archive away through the lineage, so a cumulative figure
  would count it again at every increment.
- **The `increments` list gains one entry per publication**, with:
  - `increment`, `bundle`, `reason`;
  - `release_id`, `source_release_id`, `source_fingerprint`, `increment_release_id`;
  - `added`, `dropped` (each id with its reason), and `erratum`;
  - `n_analyses_before` and `n_analyses_after`, `n_variants_before` and `n_variants_after`;
  - the count of rsID and `source_alid` changes (ADR 0112 §7);
  - `accepted_warnings`;
  - `steps` (each `{step, record, elapsed_s}`), and `elapsed_s`;
  - the splice's phase timings;
  - `manifest_sha256` and `exclusions_sha256`;
  - `archive` and `published_at`.

**The register record** is the publishing phase's (`completion-register` for OGS-00011). Its
`inputs` keep the replaced release's and add the increment records. It carries the same
`increments` list. The amendment walk ignores the increment records, because their stems are
not Store-writing steps (`amendment.STORE_WRITING_STEPS`). The `build` and `complete` records
stay as the Store's data lineage.

### 8. How the registry shows it *(this ADR)*

- **`stores.tsv` and `STORES.md`.** The Store keeps its row, and **the column definitions do not
  change.** `n_analyses`, `n_manifest` and `n_excluded` stay counts of the bundle's
  `analyses.tsv`. A pending increment is outside that file, so it changes none of them, and the
  fold changes them at publication. The route refuses before the marker unless the folded
  admitted count equals `observed.n_analyses`. A mismatch that arises any other way is refused
  where it is read: the catalog refuses the Store (`policy.py:145`), as today.
- **The Analysis Catalog.** Catalog *artifact* publication and catalog *membership* are
  separate. Every bundle file feeds the version hash, so emitting or accepting an increment
  gives a new catalog version with unchanged membership. Membership changes only when the
  fold lands. After the fold:
  - every kept `<store_id>:<analysis_id>` resolves to the same row;
  - an added Analysis appears;
  - a dropped Analysis's identifier no longer resolves in the catalog. Its audit row and reason
    stay in the bundle, and ogquery refuses the id with `UnknownAnalysisError`. ADR 0039's
    "names the same row forever" promise is amended for drops (its amendment).

  The report's "added / removed / changed" counts describe the increment.
- **Queries.** ogquery keys an Analysis on `analysis_id`. An index taken from an earlier
  release is refused by its `release_id` guard (ADR 0112 §2).

### 9. ADR 0044 after a splice *(this ADR)*

ADR 0044's additions work on an incremented release, since the splice keeps it in its parent's format series (0.3.0, or 0.3.1 with a collision record). Two of
its rules are qualified:

- **Settling.** A spliced release's post-step records (`completion-rho`, `completion-clump`,
  `completion-overview`, the Indexed Variant Subset) were written for its parent. The splice
  rebuilt each of those structures, and the increment entry records that it did. So ADR 0044
  still counts those records as current evidence for its plan. ADR 0044's settled edges apply
  to the spliced release as they did to its parent, and §6 step 7 settles one more edge.
- **The rewrite-warning gate** (`post_additions._judge_rewrite_warnings`) holds a rewritten
  Store's warnings to its `rewrite` block. After a splice, the `rewrite` block is carried as
  history. The gate also accepts a warning that appears in a published increment's
  `accepted_warnings`, by exact message. It accepts no other new warning.

## Considered options

- **A new Store id per increment.** Rejected by ruling 2: kept `<store_id>:<analysis_id>` ids
  would stop resolving, and every increment would copy a whole bundle under a new id.
- **Re-emit the whole bundle** (#478's path). Rejected. It re-resolves kept rows (2,378 changed
  at #478), needs the illegal `validated → candidate` move, and the emit refuses to replace an
  accepted bundle. The amendment check also cannot tell it from an undeclared rewrite.
- **Append the new rows to `analyses.tsv` at emit, and let the declaration say they are
  pending.** Rejected. The catalog would refuse the Store while the counts disagree. If a
  pending add and a hand drop kept the count equal, it would serve the pending row. Every
  reader would need to learn the declaration.
- **Append them as excluded "pending" audit rows, and flip them at publication.** Rejected. It
  conflates pending with refused, counts pending rows in `n_excluded`, and still edits rows at
  publication.
- **A per-row `increment` column in `analyses.tsv`.** Rejected. It changes every row's bytes,
  and it adds a column to every bundle's schema.
- **Declare increments in `release.yaml`.** Rejected. `release.yaml` is the accepted identity
  file, and the added rows' sidecars need a home.
- **Keep the original build's `work/` files, and fold the published increments over them in the
  check.** Rejected. Every reader of the baseline would need the fold: the amendment check,
  `build_manifest_input` and `register`'s `n_analyses` fallback. Rewriting the files at
  publication, with their sha256 recorded, keeps one meaning: the published Store's membership.
- **Hold the run lock for the whole 7–11 h run.** Rejected. It would block every other route on
  the Store for that long. The fingerprint checked under a short lock gives the same guarantee.
- **Re-validate in the registry.** Rejected. ADR 0112 has the splice print its verdict, and
  `validate` runs once.
- **Attribute new warnings to added Analyses by their text.** Rejected. The verdict's warnings
  are strings, so attribution would be parsing. The owner accepts each one by its text.
- **Accept fresh digests, or paths and mtimes, as pins.** Rejected. They show what is there now,
  not what the build read. The owner attests instead.
- **A new Release Status for a bundle being incremented.** Rejected in favour of a status per
  increment, so the bundle never moves backwards.
- **A cumulative `build_elapsed_s`.** Rejected (§7).
- **Allow replace and re-admission now.** Deferred (§2).

## Consequences

- OGS-00011's first increment (#561) is one emit, one attestation, one owner acceptance bound to
  its 89 reviewed ids and its bytes, and one `publish-increment` run under the Store build
  gates.
- A defect removal at OGS-00032/33's size is a drop-only increment with an erratum, rather than
  a rebuild.
- An accepted bundle may change in a fourth way: a published increment folds in.
- The bundle's row order stays the published release's Analysis order through every
  increment.
- The route depends on #521 (`info` provenance, `n_analyses` and `--fingerprint`; the splice's
  verdict and counts) and #522 (`ld-panel-digest`). It refuses rather than proceed without
  them.
- A forced rebuild of an incremented release builds the union from scratch and starts a new
  lineage. The earlier increments stay in the bundle as history.

## Amendment, 17 December 2026: when a correction keeps its IDs (#625)

**Conditions for future work only.** The owner's rulings on #625 set the conditions below:
[identity](https://github.com/opengwas/opengwasdb-stores/issues/625#issuecomment-7814302196),
[the unregistered intermediate](https://github.com/opengwas/opengwasdb-stores/issues/625#issuecomment-7814320588),
[recovery](https://github.com/opengwas/opengwasdb-stores/issues/625#issuecomment-7819421551),
[clarifications](https://github.com/opengwas/opengwasdb-stores/issues/625#issuecomment-7819727992)
and [final scope](https://github.com/opengwas/opengwasdb-stores/issues/625#issuecomment-7820305734).
**They do not yet enable any correction.** Every current refusal and rule stands, §2's
refusal of a replace and §6's checks included, and no operating procedure is superseded.
#626 and #627 must first reconcile these conditions with this ADR, then implement and verify
the exceptions they need, repeat corrections and immutable history included, before any
cutover.
Engine [opengwasdb#596](https://github.com/opengwas/opengwasdb/issues/596) owns the proof
checks. Nothing here authorises a proof run, a Store operation or a publication.

| Outcome | Identity | Refused when |
|---|---|---|
| Imputation corrected for the same Analysis | Store and Analysis IDs kept; fresh `release_id` | an observation changes without explanation |
| Study-count N excluded (OGS-00011's 15) | IDs kept; fresh `release_id`; a durable reviewed reason recorded per ID | study-count N remains, an observation changes or is lost, any cell is filled, or a completion field is not blank |
| Material change: source, Trait, selection or Build Recipe | new Store ID (ADR 0004) | the correction route is asked to carry it |
| Defect removal | §2's drop, under a fresh `release_id`, with a Release Erratum | a later rebuild re-admits the Analysis |
| Rebuild applying a correction | public IDs kept under the same checks; fresh `release_id` for changed data | a served `release_id` would name changed data |

**Identity and history.** Each retained Analysis ID has exactly one active row, which
resolves to the corrected data, and indices are rebuilt and checked by ID. A replacement takes
its own active sidecars and adds no removal exclusion. A correction, a corrected rebuild
included, keeps the exact predecessor under its original `release_id`, with its content and
sidecars, and records a Release Erratum. The existing archive, deletion and forced-rebuild
rules are unchanged, and the existing generator exclusion input carries through a rebuild.
Acceptance binds the exact content and the accepted warnings.

**Proof for OGS-00011.** Its registered parent is Observed-Only, so it is not an eligible
completed splice source, and no 435-only splice is assumed. The older unregistered completion
may serve as the splice SOURCE only as a verified proof input, never promoted or retried as it
stands, and its historical reference-N rule must be proven for the retained data. For this
targeted case, acceptance binds, each verified separately: the content fingerprint of the
registered Observed-Only parent; the content fingerprint of the unregistered completed SOURCE;
the exact Increment and request; the original proof on the as-spliced snapshot; the exact,
independently validated enriched candidate; and the accepted warnings. A `release_id` or a
lineage account alone does not identify content. Acceptance also requires, link by link from
the registered parent:

- the repaired N and the 15 study-count removals accounted for;
- retained rows matching the verified SOURCE, and replacements their Increment;
- observations checked by Analysis ID and CPRA, and every physical index position by
  Analysis ID;
- full proof on the as-spliced snapshot;
- the enriched candidate validated independently, its analytical content shown unchanged
  from that snapshot.

Any gap, stale repair flags included, rejects reuse, and the originals are preserved. If no
compatible verified source exists or evidence is missing, the operator stops and seeks
separate approval for the smallest feasible completion or rebuild.

**Recovery.** If publication is interrupted, the operator stops. Recovery is manual and
confined to the affected Store: the operator identifies the releases, decides whether a restart
is safe, and makes that Store consistent with its registry and the current Analysis Catalog
before it is served. There is no automatic rollback and no rewind of the Analysis Catalog, and
other Stores' updates are kept. An old pinned
`release_id` resolves to its own content or refuses clearly.

### Reconciled for #626's first slice: the declaration and the fold, rehearsed in memory only

This records how #626's first slice meets the amendment above. Its contract is
[`docs/spec/increment-correction-rehearsal.md`](../spec/increment-correction-rehearsal.md). It enables no correction. Where
the work lies: #626 owns the correction's publication, its recovery and its acceptance binding,
after #627's identity guards; engine opengwasdb#596 owns the actual proof; #618 owns the generator
work and the real reviewed inputs.

- **The declaration.** An increment declares a correction in `increment.yaml`'s `corrections`
  list. Each entry is exactly `{analysis_id, outcome, reason}`, with `analysis_id` a non-empty
  string read as written, never coerced. The list is part of the declaration digest, so the
  owner's acceptance binds it. `reason` is the reviewed reason, kept for audit. Each id is
  declared once. A key written twice, `corrections` itself or one inside an entry, refuses as
  the file is read, before YAML keeps only the last and before the digest is taken. Every other
  key of `increment.yaml` is read as before.
- **The outcomes.** `imputation_corrected` keeps the whole row apart from `analysis_index`.
  `study_count_n_excluded` may change only `sample_size_column_exclusion_reason` (opengwasdb ADR
  0117). That value and the declaration's `reason` must both equal the Analysis's reviewed
  reason, and a row that already carries another reason, a fraction exclusion included, is
  refused. The reviewed reason is the table the generator already reads
  (`release_policy.sample_size_column_exclusions`, #618), looked up as the generator does: by
  the row's `source_analysis_id`, or its `analysis_id` when that is blank. The caller reads it with the
  generator's reader and passes it in, so the registry takes no dependency on Manifest
  Generation. The headline sample size (`sample_size`, its kind and scope, `n_cases`,
  `n_controls`) is kept, because a correction excludes per-variant N only. Excluding N does not
  show that the completion is blank. That is #596's proof.
- **Refused changes.** A change to the source, the Trait or the selection is material, and
  points to a new Store ID (ADR 0004). So is a change to the target identity in
  `sidecars/analysis_targets.tsv`. A declared `material_change` is refused the same way. Any
  other changed column is refused as a change no outcome makes, not as a material change. A
  declared `defect_removal`, or a replacement row that excludes its Analysis, refuses and points
  to §2's drop with a Release Erratum.
- **A bundle without the column.** A bundle without that column cannot take the study-count
  outcome. The refusal directs the operator to regenerate the bundle from its reviewed inputs,
  so the generator emits the column. A rehearsal never adds a column. The two existing
  fraction exclusions keep their reasons whatever the correction does.
- **The right to replace.** A correction replaces only an Analysis that the bundle admits, under
  that Analysis's own id. It needs one admitted row in the increment, and that row may not also
  be dropped. An excluded audit row is never re-admitted, and a new id is an add. Any other
  row whose id the bundle already holds is still refused by §2.
- **A correction stands alone.** An increment that declares a correction carries exactly its
  declared replacements: no ordinary add, undeclared replace or drop. Each of those is an
  increment of its own, under §2's unchanged rules.
- **Sidecars agree by id.** An increment that corrects may name only its own rows in its
  sidecars. It holds one row per Analysis where the schema says one: quality checks, ancestry,
  SD estimation and targets. A sidecar such as `sparse_regions.tsv` keeps several. It carries
  no exclusion row for an active replacement. It carries a row for the replaced Analysis in
  every sidecar that held one. The fold swaps exactly the replaced Analysis's rows, so every
  other Analysis's rows, several per Analysis included, are kept. Its `source_analysis_id`, in
  any sidecar, is the manifest's where the row carries one, else one its predecessor recorded in
  any sidecar. With no predecessor identity to check against, it refuses.
- **History before supersession.** Every declaration is held to its exact shape, published and
  withdrawn ones included. A declaration alone supersedes nothing. An id is replaced only when
  a well-formed declaration's increment carries its actual replacement row and, for a
  published increment, that row and its sidecars are the same underlying Analysis as the
  earlier published increment's retained evidence. Only such an id is spared §2's refusal or
  retires an earlier row. A published increment's active rows must still carry its own
  sidecar evidence in the bundle. A predecessor changed after it was folded therefore refuses
  the next correction. A superseded row and its evidence stay in their own
  `increments/<nnnn>/`. Where the predecessor is the bundle's own row, its immutable original
  is the publication stage's.
- **A withdrawn correction is history.** §3 opens increment n+1 once n is withdrawn, and keeps
  n. A withdrawn correction's declaration is still held to its exact shape. The ids it names
  and its rows actually carry are spared only §2's refusal of an id the bundle holds, so it can
  be kept beside a later increment, a later correction of the same id included. It is never
  rehearsed, confers no right to replace and supersedes nothing. Its other rows are judged as
  any withdrawn increment's are: an undeclared row with a held id still refuses, and a
  withdrawn mixture is not refused as a mixture, since withdrawal is its remedy. Its ordinary
  new add stays free after a later published ordinary increment admits that id. The rehearsal
  proves that admission: the later increment declares no correction, and the bundle's one row
  for the id is that increment's row. An id the bundle held at withdrawal, or holds through a
  later correction or an unverified row, still refuses.
- **The fold.** `increment.fold(b, n)` keeps its signature and refuses any increment with a
  `corrections` key, whatever its value: null, empty, a mapping or a list. Only
  `ogstores.correction.rehearse` reaches the private fold with the validated ids, and only
  after the checks above, on the bytes it checked. It removes the replaced Analysis's active
  row and sidecar rows. It appends the increment's rows after the kept rows in ADR 0112 §2's
  splice order, and renumbers `analysis_index`. It writes no removal exclusion. It splits
  tables only at the physical TSV records the strict reader reads, so a line separator inside
  a field stays in its row, and every folded table is read back with that reader. The rehearsal
  reads the bundle again from its files, so eligibility, the checks and the fold judge the
  same bytes, and it checks the folded outcome: exactly one active row for every retained and
  corrected id, no exclusion row for an active id, one row per Analysis in a one-row sidecar
  and, given the reviewed mapping, only reviewed opt-outs of per-variant N. The build exclusions
  and the reviewed fraction exclusions stay as they were, apart from the study-count one.
- **Still refused.** `increment.check` refuses any `corrections` key. That covers
  `bundle-check`, `amendment.increment_changes`, and so the route's plan, stage and
  publication. `emit --increment --from` refuses a rendered `increment.yaml` with the key,
  whatever its value, and writes nothing. `ogstores.correction` writes nothing, and no publication module imports it.
- **Left for later.**
  - #626's publication stage, after #627: acceptance bound to the parent and intermediate
    fingerprints, the proof scope and the accepted warnings; the splice report's `replaced`
    set in `increment_changes`; the immutable predecessor, the erratum and the Validation
    Record; manual recovery. *Implemented (#619):* `pixi run publish-correction` publishes an
    accepted, staged correction against an acceptance record that binds each of these. It
    reviews every Analysis map through `opengwasdb info --analysis-map` against the source,
    drop list and Increment manifest, and archives the predecessor. Recovery stays manual. The
    splice report's `replaced` set is not read: the route publishes no Increment Bundle, so
    `increment_changes` is untouched. After its first review (25 Dec 2026), each link must drop
    and add the same ids, and must carry its own full engine proof, bound to the link and
    covering every kept and added Analysis; a deferred proof needs a bound `--prove-only`
    report. The registered predecessor is bound by full fingerprint. The correction stands as
    the completion phase's producer, and refreshes the derived `work/` files inside its
    transaction, so ordinary runs, Increments and corrected rebuilds work on the corrected
    Store. Details: `docs/spec/store-release-workflow.md`.
  - opengwasdb#596: the observation, cell and completion checks.
  - #618: the real reviewed inputs and the 15 IDs.

## Amendment, 27 December 2026: an Increment may be resolved by another engine build

**The owner's decision** *(owner)*. Gibran Hemani decided on 27 December 2026, in the
orchestration of [#643](https://github.com/opengwas/opengwasdb-stores/issues/643) (option C of
its first-round resolver report):

> An Increment may be resolved by another engine build than the bundle was. The settings must
> match exactly. The build is recorded, and may move only when a reviewed comparison shows that
> the resolution rules agree.

**Why.** Before this, the settings digest that §1 and §3 compare bound the resolver's identity
(its version and the checksum of its resolve module) with the settings. OGS-00011 was resolved
by opengwasdb 0.14.1, and the install its release config names no longer exists. Every
Increment then had two outcomes, both bad:

- Resolve with a surviving 0.14.1 install. Its records lack what later engines measure, so
  every Analysis resolved afresh would lack it too.
- Resolve with the pinned engine. Its identity gives another digest, and §1 then calls for a
  new Store id.

The decision keeps the Store id and the exact settings, and moves the engine only on evidence.

**How it is applied** *(this amendment)*:

- **The digest is split.** A resolution receipt records `settings_digest` over the resolver
  settings and their declared files' checksums only, with `settings_formula: 2`. It also
  records `checkpoint_digest`, which adds the build as before. Resolution Records are filed
  under `checkpoint_digest`, so records of different builds never mix.
- **Old receipts keep their stored value.** A receipt without `settings_formula` is checked by
  the old formula, with the build its own contract records. OGS-00011's `79e2d2c3…` still
  verifies against its committed release config, even though that install no longer exists.
- **The build is compared on its own.** The receipt's contract records the build
  (`opengwasdb_version`, `opengwasdb_resolver_sha256`). Where the release config's build
  differs, `generate-candidate --increment` reads `docs/data/reviewed-resolvers.json`
  (`ogstores-reviewed-resolvers-v1`). Each review there names at least two builds that agree,
  each by version, resolve-module checksum and commit, with what was reviewed, the evidence,
  what it does not cover and the date. Without a review naming both builds, the Increment is
  refused, naming both. With one, the Increment's `resolver.build_review` records the
  review's checksum and date and the two builds. Its first review is the owner's of the same
  day: opengwasdb 0.14.1 and 0.45.0 agree for OGS-00011, from 40 of its Analyses resolved
  again. A build is its version and module checksum, so a later pin needs a review naming it.
- **Every route passes one check.** `manifest_generation.resolution_agreement` compares the
  receipts behind an Increment's rows with the Store's: settings read back from each receipt
  by its own formula, the pinned admission settings, the shared policy a Shared Hybrid pins,
  the Source Collection of any other Store, and the build. Generation, `emit --increment`
  (also `--from`) and `bundle-check` all run it. A receipt is read only by its recorded sha256.
- **Records from the old build stay valid.** An Analysis nothing has changed keeps its record
  and its published row: an Increment re-renders no kept row (§3). Records for the new
  Analyses are resolved fresh under the new build's checkpoint.

**The comparison the owner asked for.** Forty published OGS-00011 Analyses that no reviewed
table changes were resolved with the pinned engine (0.45.0, `f78ef45b`). Every resolved field
was then compared with the published rows and records. That result goes to the owner. It is not
recorded here, and no review is written until the owner has accepted it.

## Amendment, 29 December 2026: a Dense Store takes an Increment

**The owner's decisions** *(owner)*, made by Gibran Hemani (`explodecomputer`) on 29 December 2026 and
recorded on [#647](https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8187834289):

- ukb-d joins OGS-00009 by a Dense splice, and this ADR is extended to Dense Stores;
- a new Analysis's variant that has a row in the Store is kept, whether an Analysis observed it or the
  LD panel added it. One that has none is dropped, and counted.

The engine's half is opengwasdb ADR 0125, accepted the same day. *(this amendment)* The rest is how the
registry carries it out:

- **Scope.** A Reference-Completed Dense bundle that completes its own Store, whose Validation Record
  says format 0.4.0. An Observed-Only or 0.3-series Dense bundle is refused, as ADR 0125 §10 refuses
  its splice.
- **The steps are the Dense ones**: `build-dense-vcf --increment-of`, `complete-dense --increment-of`,
  the Observed-View Check and `splice-release`. The build is given no Variant Reference, because its axis
  is the Store's own. `build-dense-vcf` keeps no checkpoint, so an interrupted build starts again. An
  interrupted completion resumes.
- **The attestation.** It states the dbSNP files the Store's build read, which no Dense release built
  before engine 0.51.0 recorded, with `attested_by` and `evidence`, beside what identifies the release. It takes no
  `source_assembly`, `variant_reference_sha256` or `reference_panel_sha256`: the Store's axis stands in
  their place (ADR 0125 §5), and an Increment may come from GRCh37 or GRCh38 files.
- **Admission Records are kept, and a drop needs all of them.** A Dense release holds only its
  Admission totals. So a drop or a replacement gives the splice the record of every build that made
  the release, oldest first: `<id>/store.opengwasdb.admission`, then
  `<id>/work/increments/<nnnn>/admission` for each Increment in the live lineage that added Analyses. One
  that is missing refuses the plan by name. An add needs none. These directories are evidence for as
  long as the release is served, so they are not cleaned up with the Increment's private Stores.
- **What the axis lost is published.** The Increment's `published` block, the Validation Record's
  `increments` entry and the register record hold `increment_rows`: for each added Analysis, the rows
  its source gave and those with no place on the axis. `release_note` sums them, and
  `publish-increment` prints it. A splice whose lineage doesn't count every added Analysis is refused.
  The entry also holds `eaf_baselines_filled` for an add and, for a drop, how many variants it left with
  no observed cell.
- **Exclusion columns.** `analyses.tsv` in OGS-00012 to OGS-00016 has no `exclude_from_build` or
  `inclusion_reason`. The first drop's fold adds both, blank for every other row.
- **Not carried:** an Increment's own `sidecars/not_imputed.json`. `complete-dense` takes no such table,
  so the contract refuses one on a Dense bundle.

## Amendment, 1 January 2027: a reviewed build and completion may be kept for a later splicing engine

**The owner's decision** *(owner)*. OGS-00009's first Increment was built and completed by
opengwasdb 0.57.1, and its splice was then refused by a rule of that engine (opengwasdb ADR 0112,
ruling 10). On 31 December 2026 Gibran Hemani (`explodecomputer`) was asked to change the rule, and
told that the splice would then resume from the kept build and completion, or run them again
(about 13 hours) if they could not safely be reused with the changed engine. The answer was "Yes"
([#647](https://github.com/opengwas/opengwasdb-stores/issues/647)).

**The rule** *(this amendment)*. §6 held every step to the splice's engine. A build and a
completion may now name another, only where `docs/data/reviewed-kept-steps.json`
(`ogstores-reviewed-kept-steps-v1`) keeps them. Each review there names one Store, one Increment,
its accepted content's checksum, each kept step's Step Record by its checksum, the full commit that
ran them and the full commit that splices, with what was reviewed, the evidence and the owner's
confirmation. So:

- a review covers one Increment and one pair of engines. Another pin move needs another review;
- the Observed-View Check, the splice and its plan are never kept: all run under the splicing
  engine, so the kept Stores are checked again (8 minutes for OGS-00009);
- a review holds only while every record it names is the one on disk, byte for byte. A step run
  again changes its record, and is not the one reviewed;
- nothing else is relaxed. A stage still requires a successful record of the plan's command, its
  outputs, and a start record naming the engine that ran it and the same accepted content;
- an unreadable receipt, or one entry in it that is not exact, keeps nothing;
- a stage and its publication both ask, and both read the receipt again;
- the Validation Record names both engines, each on the phases it ran.

**What a review must show.** That every change between the two engines leaves the kept steps'
output as it would be: by reading the difference between them, and by measuring, on the
Increment's own sources, whatever that reading cannot settle.

## Amendment, proposed 1 January 2027: a reviewed comparison may move the resolver's variant list

**Not decided.** This is the owner's decision, asked with OGS-00032's first Increment
([#647](https://github.com/opengwas/opengwasdb-stores/issues/647)). Nothing uses it until the owner
confirms a review that states it.

**Why.** OGS-00032 and OGS-00033 were resolved on 5 November 2026 by opengwasdb 0.3.3, against the
gnomAD variant lists of that time. Those lists carry no format marker, and order an indel's alleles
otherwise than the lists regenerated on 17 November 2026. The engine now refuses a list without the
marker before it reads a row. So the settings cannot match exactly, as the 27 December amendment
requires, and neither Store could take an Increment under its own id.

**The rule.** A review in `docs/data/reviewed-resolvers.json` that names exactly two builds, the
Store's and the new one, may also carry `variant_reference`: `from` and `to`, each a path and a
sha256.

- **The Store's receipt must prove `from`.** Its receipts predate `resolver_variant_reference_sha256`,
  but the settings digest they stored binds that checksum. The receipt must read back with `from`'s.
- **The Increment's receipts must name `to`**, by path and content, and one build: one Increment is
  resolved by one build against one list, whichever Source Collection a receipt is for.
- **The review names its builds in order**, the Store's first, and holds that way only. A review that
  doesn't state the lists never lets one move, and two Stores of one build may have a review each,
  told apart by their lists.
- **A shared Hybrid's policy names the list too.** So a Store is declared shared with the new list, as
  OGS-00032 is. One already declared under an old list is not covered, and there is none.
- **Nothing else moves.** Every other setting, file and admission rule is compared as before, and the
  Increment records the review's checksum, which covers the two lists.

The list decides no admission. The resolver counts a source's rows on and off it, and the build has its
own axis. The review must show that by measurement: the Store's own Analyses, resolved under both.
