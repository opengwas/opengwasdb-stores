# Store Release workflow

How an accepted Release Bundle becomes a validated Store Release.

Governed by [ADR 0022](../adr/0022-flat-opaque-store-ids.md) (flat opaque store IDs) and [ADR 0023](../adr/0023-the-registry-store-seam-is-a-command-line.md) (the seam is a command line). Everything below follows from ADR 0023's single rule:

> The only thing this repository computes is an `opengwasdb` command line.

This document specifies Phase A (bundle to store). Phase B (what produces a bundle) is at the end, and is deliberately out of scope until Phase A is small and boring.

## Repository layout

```text
stores.tsv                      generated  master list, one row per Store Release
STORES.md                       generated  human view of the same
stores/
  OGS-00042/
    release.yaml                           identity, label, status, lineage, provenance
    build.yaml                             the recipe
    analyses.tsv                           membership; opengwasdb owns the schema
    summary.yaml              generated    review view derived from analyses.tsv
    validation.yaml          written back  merged evidence from the run
  by-label/                  generated     finngen-r13-pilot-20 -> ../OGS-00042
src/ogstores/                              bundle.py plan.py paths.py manifest.py run.py index.py register.py release.py
workflow/Snakefile                         Phase A: scans stores/, wires every release
workflow/release.py                        Phase A operator entry point (pixi run release)
workflow/generate.smk                      Phase B: coarse wiring for one candidate (issue #153)
resources/reference-resources/<id>/        resource.yaml
resources/annotations/                     post-release curated metadata
resources/generators/<family-id>/          Phase B
tools/                                     repository tooling, neither a package nor an input (ADR 0038)
tests/
```

Artifacts live outside git, at a path that is a pure function of the store ID:

```text
<artifact-root>/OGS-00042/
  source/                    acquired or filtered source files
  work/                      checkpoints, scratch, logs
  work/analyses.tsv          derived build manifest: the bundle's analyses.tsv
                             with exclude_from_build rows removed
  work/analyses.exclusions.json   audit sidecar naming the dropped rows
  work/sparse_regions.tsv    a region-filtered bundle's recorded regions,
                             staged for the build that records them (#459)
  work/besd_file_sets.tsv    the table of BESD file sets a bundle lists,
                             staged for the build that reads them (#742)
  work/not_imputed.json      a bundle's bound not-imputed table, staged by
                             the step that reads it, a Hybrid completion (#618)
  records/<step>.json        one per executed step
  store.opengwasdb           the Store Release
  store.opengwasdb.partial   transient staged destination
  store.opengwasdb.admission the build's Association Admission record (#428):
                             build evidence kept with records/, not published
  records.before-force-<UTC>/   transient: a forced run's copy of records/
  publication.json           transient: a publication in progress (#195)
<artifact-root>/.release-locks/<id>.lock   one release's run lock (#195)
  replaced/<UTC>/            archive of a release a forced run replaced:
                             store.opengwasdb, records/, validation.yaml;
                             a completion phase's keeps no store.opengwasdb
<artifact-root>/by-label/   generated symlinks
```

`/data/opengwasdb/stores-0.4.0` is the built-in default root, as the tracked `ogstores.yaml` names it since #602 (`/data/opengwasdb/stores`, the previous root, is the rollback); the workflow resolves the real root from configuration (see "Artifact root comes from configuration").

## `release.yaml`

Registry identity and provenance. Never read by `opengwasdb`.

```yaml
store_id: OGS-00042
label: r13-pilot-20                 # source-natural display name; not an identifier
access_posture: public
status: built                       # candidate|accepted|built|validated|superseded|withdrawn
trial: false                        # true on a Trial Store Release: deliberately small, never served (#321)
derived_from: ~                     # a two-id completed child's parent (ADR 0007); none when a release completes its own Store
superseded_by: ~                    # on a superseded release, the release that replaced it (#321)
created_at: '2026-08-18T08:51:59Z'
source_snapshot_id: finngen-r13-manifest-2026-05-12
generator:                          # how the bundle was produced (Phase B)
  version: sha256:1800b9cf...
  commands:                         # executed command log, in run order
    - Rscript resources/generators/lib/source-formats/finngen-r13-dense/generate.R --config=resources/generators/finngen-r13/config-pilot-20.yaml --mode=emit
notes: |
  ...
```

The file trims to identity, lineage, Release Status, creation time, source
snapshot identity, the generation command log, and prose (issue #136, ADR 0029).

`trial` is the one fact that separates a Trial Store Release from a production
one: a deliberately small Store Release that exercises a Source Collection,
Source Format or Store Layout while the generic release pipeline is being
developed and tested. It is descriptive, so it is not a Release Status and not a
serving decision; the Analysis Catalog's serving policy excludes every Trial
Store Release (ADR 0008, #323). Absent means `false`. Only a YAML boolean is
accepted: the loader follows YAML 1.1, so the unquoted spellings `true`, `yes`
and `on` (and `false`, `no`, `off`) are booleans, while a quoted `trial: "yes"`
is a string and `trial: 1` a number. `bundle.check()` refuses those, and a
reader that does not gate on `check()` -- the master list, the catalog -- raises
rather than read one as `false`, because either reading would serve a Trial
Store Release or hide one.

`superseded_by` pairs with the `superseded` Release Status: it is required
there, and refused on a release in any other status. It names the Store Release
that replaced this one, which is what lets the Analysis Catalog keep an old
identifier resolvable by pointing it at its successor (#323). Like `trial` it is
a descriptive fact about the release rather than a serving decision, so the
registry records it and the catalog decides what to do with it (ADR 0008). The
successor must be a registered Release Bundle, which `bundle.check()` resolves
exactly as it resolves `derived_from` (both are the Release Lineage stage).

### Status lifecycle and transitions

A Store Release progresses through an explicit status state machine:

```text
candidate ──> accepted ──> built ──> validated ──> superseded
    │              │          │            │            │
    └──────────────┴──────────┴────────────┴────────────┴──> withdrawn
```

- `candidate` — Phase B output under evaluation; `validation.yaml` optional; unresolved rows tolerated. Transitions to: `accepted`, `withdrawn`, `superseded`.
- `accepted` — Frozen as build input for Phase A. Transitions to: `built`, `withdrawn`, `superseded`.
- `built` — Built by `opengwasdb`; `store.opengwasdb` produced. Transitions to: `validated`, `superseded`, `withdrawn`.
- `validated` — Passed `opengwasdb validate`; terminal release step complete. Transitions to: `superseded`, `withdrawn`.
- `superseded` — Replaced by a newer Store Release. Transitions to: `withdrawn`.
- `withdrawn` — Retracted/withdrawn release (terminal).

`bundle.RELEASE_STATUS_MEANINGS` says each of these for a reader who sees one on a Store (og-dev-hub's Stores page), in this order; a status added without its meaning fails `tests/bundle/test_status_meanings.py`.

**Buildable statuses** (#247). Phase A builds a bundle only when its Release Status is `accepted`, `built` or `validated`. `accepted` is the human-frozen input the build rests on; `built` and `validated` stay buildable so that a re-run, or a `--config force=1` replacement, still goes through. `candidate`, `superseded` and `withdrawn` are refused, as is a bundle with no valid status. The rule lives in the Release Bundle contract (`bundle.BUILDABLE_STATUSES`, asked through `bundle.is_buildable`, `bundle.build_refusal` and `bundle.partition_buildable`); the Snakefile's `all` target, its `onstart` check and the release entry point all ask it rather than restating it. A candidate's refusal says how to accept it; a superseded or withdrawn release never returns to `accepted`, so a replacement is a new Store Release.

#### The Release Status a Validation Record gives

`register` writes one of four verdicts. Which of them gives `validated` was decided in review on 7 Oct 2026 (#195), and `bundle.check()` enforces it: a `validated` release whose `validation.yaml` status is anything else fails `bundle-check`.

| Validation Record `status` | Release Status | Reason |
|---|---|---|
| `passed` | `validated` | `opengwasdb validate` passed with nothing to report. |
| `passed_with_warnings` | `validated`; the warnings stay in the record | `validate` exits 0 with `ok: true`. Its warnings are non-blocking by definition, because `errors` is the blocking list. ADR 0023 has this repository record `opengwasdb`'s verdict rather than re-judge it. The warnings stay visible: the record lists them, and the master list publishes `validate_status: passed_with_warnings`. A warning that should block belongs in `opengwasdb` as an error. |
| `failed` | never `validated` | A failed validate step publishes nothing, so `register` writes no record for it. |
| `not_run` | never `validated` | There is no verdict. |

A `built` release may carry any of the four. Moving it to `validated` remains a reviewed edit to `release.yaml`.

## `build.yaml`

The recipe, and the only input to `plan()`. Every value is either a registry fact or an `opengwasdb` flag.

```yaml
store_id: OGS-00042
layout: dense                       # dense | ragged | hybrid
completion_state: observed_only     # observed_only | reference_completed

build:
  command: build-dense-vcf          # an opengwasdb CLI subcommand; never a Python path
  options:                          # opengwasdb flag names, passed through verbatim
    source-reader-capability: opengwasdb.finngen-r13
    source-assembly: hg38
    n-workers: 8
    chunk-variants: 1000

post:
  top_hits: true                   # met by build-dense-vcf itself on Dense; Ragged plans build-ragged-top-hits
  overview: true                   # Dense/Hybrid only; Ragged's envelope excludes overview.html
  clumps: true                     # opengwasdb clump, every layout, 0.3.0 only (#526)
  ld_stores:                       # required with clumps; never defaulted
    AFR: /data/opengwasdb/ld-stores/hgdp1kgp-v2-AFR/hgdp1kgp-v2-AFR-k10.store
    EUR: /data/opengwasdb/ld-stores/hgdp1kgp-v2-EUR/hgdp1kgp-v2-EUR-k10.store
```

`post` carries only the choices a Release makes differently from the defaults:
`rho: false`, `clumps: false` and `validate: true`. `plan()` applies those defaults when a recipe
omits them, and a recipe that states either key still wins. `top_hits` and
`overview` are always explicit because they genuinely vary between releases --
`overview` especially, since Ragged's closed Store envelope excludes
`overview.html` and defaulting it on would re-enable a step the planner then
refuses (ADR 0027, issue #128).

**`post.clumps` and the LD Store mapping (#526).** `post.clumps: true` plans
`opengwasdb clump <store> --ld-store ANCESTRY=PATH …`, the in-place Clumps of the
Store's 5e-8 tier (opengwasdb ADR 0106, spec §18.1). It is planned as `post.rho` is, by
the same `_post_steps` and in the completion phase as well as the build phase, after
`top-hits` and `rho` and before `overview` and `validate`, on every layout (the engine
clumps Dense, Ragged and Hybrid Stores at 0.3.0). Like `rho` it is a re-runnable in-place
addition (ADR 0034).

The mapping is the recipe's `post.ld_stores`, a mapping from Assigned Ancestry to the LD
Store's path, **explicit and never defaulted**. It sits in the recipe, not in
`ogstores.yaml`, because it is a build input that the bundle freezes, as `besd_prefix`
is: the bundle then names exactly the LD Stores a Store's Clumps were made against, and
`plan()` stays a pure function of the bundle and the artifact root, so `stores.tsv`'s
`build_command` and the runtime guard need no second source of configuration. A recipe
with `post.clumps: true` and no mapping is refused at planning, and by the bundle check,
naming `post.ld_stores`. The pairs are rendered sorted by ancestry. The LD Stores are
`hgdp1kgp-v2-AFR`, `-AMR`, `-EAS`, `-EUR` and `-SAS` and `panukb-EUR-k15` under
`/data/opengwasdb/ld-stores/`; each path in the mapping names the LD Store itself
(`hgdp1kgp-v2-EUR/hgdp1kgp-v2-EUR-k10.store`), not the directory that holds it, which
`opengwasdb.ld.query.ldstore.open` cannot open. An Analysis whose ancestry has no LD Store is not filtered
here: the engine counts it unclumped and reports it under `not_clumped.no_ld_store`.

The planned `validate` carries the same `--ld-store` pairs when `post.clumps` is declared,
so that `clumps.reclump` runs instead of being reported as a skip. A recipe may also
declare `post.ld_stores_y` and `post.ld_stores_mt` (#572). Both steps use the same
`--ld-store-y` and `--ld-store-mt` pairs, sorted by ancestry within each mapping.
Every Y or MT entry needs an ordinary `post.ld_stores` entry for that ancestry.
The flags are for an ancestry whose `--ld-store` does not hold the chromosome: an LD Store, a Genotype Store before
0.3.0, or a standalone 0.3.0 Y or MT Store beside a primary that lacks it (opengwasdb ADR 0113 D7, as the engine's
`clump --help` says). A 0.3.0 one-Store Genotype Store given as `--ld-store` already holds its Y and MT, so it needs
neither flag; the flag refuses a Store that holds other chromosomes beside Y or MT. Where the ancestry's primary already
holds the chromosome, a flag naming another path is refused, and one naming the same path is accepted as that Store, so a
recorded splice replays unchanged. **EUR's Y and MT are standalone Stores beside the Pan-UKB primary**, whose LD Store
has neither: a Genotype Store of HGDP+1kGP EUR's Y alone and one of its MT alone, each given with its flag. The one EUR
Store of the recipe cannot stand in for them there.
An ancestry key cannot contain `=`, which separates it from the path in the CLI.
For a CPRA recipe or a recipe declaring these optional mappings, validation takes
the mapping even when the recipe skips the Clumps step. Each path is an explicit
input of any Clumps or validation step that uses it.

`register` records `observed.has_clumps` (null when the recipe plans no
`clump` step, as `has_rho`) and the
`n_loci_5e8` and `n_unclumped_5e8` the step's JSON printed; the engine prints both as null
when it clumped nothing, which is recorded as null. The runtime guard probes `clump` like
any command a scheduled plan names.

A Reference-Completed release completes its own Store under its id (ADR 0037). It is the same file plus a `complete` block, with `completion_state: reference_completed` and no `derived_from`: the `build` block builds and publishes the Observed-Only Store, and the `complete` block then completes that published Store and replaces it. The recipe names no Store path, because completion's source is the id's own Store path. `bundle.check()` requires both blocks of such a bundle and names the one that is missing. `plan()` plans it for every layout (`plan.py` below). A Ragged release's `complete` options must name the `ld-panel` and `ancestry` it completes against, and the Observed-View Check is given both (below). A bundle that carries `sidecars/sparse_regions.tsv` records those regions in its Store: `plan()` gives the table to its build step as `--regions`, and refuses a `build` option that renders the same flag (#459, opengwas/opengwasdb#430). The completion phase takes no such flag: it reads the `regions.tsv` the build kept. A bundle that records none plans exactly as it did before #459. A bundle that carries `sidecars/not_imputed.json` gives it to its Hybrid completion as `--not-imputed` (#618); see [Not-imputed table](#not-imputed-table).

```yaml
store_id: OGS-00043
layout: dense
completion_state: reference_completed

build:
  command: build-dense-vcf
  options:
    source-reader-capability: opengwasdb.finngen-r13
    source-assembly: hg38

complete:
  command: complete-dense
  options:
    ld-panel: /data/opengwasdb/reference/ld/hgdp1kgp-hg38
    ancestry: EUR
    n-workers: 16
```

A two-id Reference-Completed child, the form from before ADR 0037, has a `complete` block instead of `build`, and its parent is `release.yaml`'s `derived_from`, whose artifact path is a pure function of that ID. Existing two-id bundles (OGS-00002, OGS-00022, OGS-00023) stay valid; nothing new should take that form.

A Build Recipe that reads its sources through `opengwasdb.column-map` also carries a top-level `column_map: {name, sha256, file}` binding (`file` absent for a built-in), and its bundle a `column_maps/<file>` ([the binding](../release-metadata-schema.md#column-map-binding)). `options` may not pass `column-map`: `plan()` composes the flag from the binding.

### Artifact root comes from configuration

The Build Recipe says *what* to build; configuration says *where* it lands. An accepted bundle is immutable, so an absolute artifact path inside one would bind that bundle to the machine that created it and hardcode that machine's filesystem into the master list's `build_command`.

`paths.artifact_root()` therefore resolves the root in precedence order:

```text
1. workflow config override   pixi run release OGS-00042 --config artifact_root=/path
2. environment variable       OPENGWASDB_ARTIFACT_ROOT=/path
3. repository config file     ogstores.yaml: artifact_root
4. built-in default           paths.DEFAULT_ARTIFACT_ROOT
```

A workflow config override and the environment variable are per-invocation overrides for CI, a developer laptop, or a one-off run. Name the Store Release ids before `--config`, because it takes every word after it as a `key=value`. The `release` and `release-dry` tasks pass those words to Snakemake as given; they once ended in a bare `--`, which made Snakemake read the override as a target (#195). The tracked `ogstores.yaml` names this deployment's default root and is the reviewed place to change it. `plan()` never reads the root from `build.yaml`: the workflow resolves it once and passes it in, and the build command published in the master list is rendered under the same resolved root.

### Staging beside the serving Artifact Root

For a side-by-side rebuild (#567), `pixi run release --stage` and `pixi run
release-dry --stage` require explicit, absolute `--config artifact_root=...`
and `registry_root=...` values. Set `OPENGWASDB_SERVING_ARTIFACT_ROOT` to the
Artifact Root in use and `OPENGWASDB_SERVING_REGISTRY_ROOT` to the `stores/`
directory of its registry checkout. The two environment variables describe
the protected deployment and require `--stage` on the operator command.
A staged release, rewrite or Increment is also held to the serving
deployment's identity history, read only (`release_identity.serving_history`,
#627): it cannot claim a `release_id` that serving has registered, serves
live or has archived, and refuses when that history cannot be read. A staged
rebuild of a served release therefore declares its `release_revision`.

The staged Artifact Root holds Stores and records under their usual
`OGS-xxxxx/` paths. The separate staged checkout holds the Release Bundles
and Snakemake metadata. Every Snakemake the entry point starts for a staged
run, its dry run and its metadata cleanup included, is given `--directory`
and `--persistence-backend-db-url` naming that checkout and the database
Snakemake's built-in backend would use there (`release.staged_history_options`,
#618). Snakemake reads a profile's settings as defaults that its command line
overrides, so a profile inherited through `SNAKEMAKE_PROFILE` or a workflow
profile cannot move the history elsewhere. The backend a profile selects, file
or database, is kept. A run that is not staged is unchanged. Before taking locks, the entry point resolves aliases
and symlinks, checks both possible serving checkout locations when the
serving registry is linked elsewhere, and refuses paths that escape the
staged trees. It checks the selected Store Releases, their lineage parents,
and the shared workflow directories. It also refuses when a serving Store,
step record or Release Bundle resolves into those staged destinations.
This includes links from a different serving Store Release ID. The serving
check uses the release and bundle directories and their immediate entries
at known artifact boundaries. It leaves nested Store payloads untraversed.
Staged writes also refuse regular files with multiple hard links. The check
covers selected release artifacts and Validation Records, declared outputs,
the selected locks, and shared Snakemake metadata and scratch. Source inputs
remain readable, including files under the release's `source/` directory.
Lock acquisition checks the open file again before truncating it.
A named staged run recovers pending publications for those releases.
Registration checks the actual bundle and release paths. Every replay of a
pending publication, including the handoff to Reference Completion, checks
its recorded Validation Record path against the selected staged bundle.
Staged publication and replay recheck the writable tree before changing
Stores, archives or records. If that check refuses, the pending marker stays
in place. Clear the conflict and retry with the same stage arguments and
protected serving paths.

See the [cutover and rollback runbook](../staged-release-cutover.md) for the
staged Analysis Catalog and the paired deployment activation.

### Temporary files stay on the artifact root

Every step's subprocess runs with `TMPDIR`, `TMP` and `TEMP` set to `<artifact root>/<store id>/tmp` (`paths.tmp_dir`, set once in `run.step_env`), and the entry point's own Snakemake run uses `<artifact root>/.tmp` (`paths.entry_point_tmp_dir`). `opengwasdb` spills through `tempfile`, which follows `TMPDIR`, and `/tmp` is on a small root filesystem: OGS-00009's release died with `No space left on device` that way (#312). Both directories are created when missing, with no configuration. Their contents belong to the step that wrote them, which removes them; nothing here deletes the directory. A step killed mid-run (a signal, or `ENOSPC`) leaves its spill there until it is removed by hand (#316).

### The passthrough rule

`options` keys are `opengwasdb` flag names. `plan()` renders `key: value` as `--key value` and booleans as bare flags. Validation reuses the writer's declared worker count and CPRA reference paths ([ADR 0023](../adr/0023-the-registry-store-seam-is-a-command-line.md)). The Variant Reference pre-stage checks destination equality ([ADR 0031](../adr/0031-pure-planning-runtime-artifact-existence.md)). The engine owns the rest of its option schema.

Other unrecognised or invalid flags fail in the CLI argument parser in milliseconds, before any expensive work. That is the intended validation mechanism: the schema is enforced once, where it is defined.

`plan()` composes only the arguments that are the registry's own facts — store identity, the derived build manifest path, and artifact paths. Everything else comes from `options`.

### Not-imputed table

`release_policy.not_imputed` (#618, [release-config.md](release-config.md)) names the Analyses a Hybrid completion leaves Observed-Only, each with its reason: a JSON object of `analysis_id` to reason, the engine's `complete-hybrid --not-imputed` file contract. Manifest Generation carries it as `sidecars/not_imputed.json` and binds its sha256 in `build.yaml` (`not_imputed: {sha256}`, [the Build Recipe](../release-metadata-schema.md#buildyaml)). It is declared apart from `sample_size_column_exclusions`, and neither is inferred from the other.

**The declaration decides the route, not the path.** A bundle *declares* a table when it carries the sidecar or binds one (`bundle.declares_not_imputed`); one without the other is refused by name. Only for a declared table is `<artifact root>/<id>/work/not_imputed.json` (`paths.not_imputed_path`) the staged carried copy. A recipe that declares none may still name a file of its own through `complete.options.not-imputed`, at that path or any other. That file is an ordinary input everywhere: the plan passes it through, the workflow schedules on it and never stages over it, an Increment's completion keeps it, and preflight and `register` hold it to the producer's evidence like any other input. `step_input` gives it to Snakemake beside the reference pins for a completion from its own build phase and for a two-id child (`explicit_not_imputed`), whose record predecessor otherwise stands for everything else they read. So changed content with a newer mtime schedules that completion and its tail, and nothing else. A deleted file is treated as Snakemake treats any deleted input of a recorded job, a reference pin's included: it schedules nothing by itself, and a run that schedules the completion is refused naming it. No committed bundle sets `complete.options.not-imputed`. A recipe recorded with one before this, whose completion's input set did not name the file, would have that completion rescheduled once under the default `input` trigger, which the published guard refuses unless forced. With a declared table, `plan()` refuses a `complete` option that renders the same flag.

- **Plan.** A declared table's completion phase `complete-hybrid`, or a two-id child's, gets `--not-imputed <staged path>` after the rendered `complete` options, with that path among the step's inputs. The build phase plans exactly as it would without the table. `plan()` refuses a table without its binding or a binding without its table, an entry that is not a regular file inside the bundle, and a completion command that takes no `--not-imputed`, such as `complete-dense`. `bundle.check()` also compares the bytes with the binding, reads them by the file contract (`bundle.read_not_imputed_table`, not an engine import), and refuses a name the release does not build.
- **Workflow.** The table is a checked part of its Release Bundle, not a Snakemake input, and has no rule of its own. Neither the staged path nor the bundle's sidecar is in the completion's input set, so the input set Snakemake records is the same whether the bundle declares a table or not. The Snakefile's `get_steps` holds the table to its binding wherever the release is planned, dry runs included (`resources.verify_not_imputed`). It is checked there because Snakemake sets aside an input-function error for a job whose output exists, but never one raised while it plans the requested release's register job. Before a step whose inputs name the staged path runs, the `step` rule's existing pre-run check (`check_staged_column_map`) checks and stages the bound bytes again (`resources.stage_not_imputed_for_step`). The rule's own body is unchanged: Snakemake records a rule's code under its default `code` trigger, so a changed `step` body would reschedule every release recorded before it.
- **Retry and register.** Preflight, onstart and `register` compare the table digest that the producer's evidence records with the binding now (`release_identity.require_bound_not_imputed`), without reading the staged copy again. So a regenerated declaration, its table and binding both changed, does not let an older result be reused or registered. An interrupted completion restaged from it is refused, because its inputs are not the content it started from.
- **Increment additions.** The parent's table describes the parent's Analyses, and it is checked against its binding before anything is planned. An Increment whose admitted Analyses it does not name is planned without it: no `--not-imputed`, and the staged path is not an input. One that admits a name it holds is refused by name, because the parent's decision is never copied to an Analysis built anew. An Increment's `analyses.tsv` takes the parent's header, so a parent's `sample_size_column_exclusion_reason` column is kept, blank for rows with no exclusion.
- **Increment drops (ADR 0045 §2).** An accepted drop of a named Analysis takes its entry out of the active table in the same fold that makes its row an excluded audit row. `increment.fold` rewrites the table and rebinds it in `build.yaml` in place, keeping every other byte. Dropping the last name removes both the table and the binding (`increment.fold_removals`, which only ever names `sidecars/not_imputed.json`). The amendment check folds and checks a scratch copy, and publication folds the staged copy that the existing bundle exchange swaps in, so recovery compares the folded files as before. The predecessor's table remains in the bundle's history. A drop of an unnamed Analysis leaves both files byte for byte.
- **Successive Increments (ADR 0045 §§1, 5, 7).** The original completion record is kept, and it still names the staged table. So the publication records each change its fold makes to the declaration, in the same transaction: `not_imputed: {sha256_before, removed, sha256_after}` in the Increment Bundle's `published` block and in the register record's `increments` entry (`increment.not_imputed_change`). The amendment walk compares a later plan with the original record through that evidence (`amendment._not_imputed_lineage`). It is read only from a live lineage, the `increments` list of a successful register record. Each entry's evidence must equal its published declaration's, name only Analyses that Increment drops, and start from the binding the previous change left. A gated completion's own evidence, when it names the staged table, must be the declaration the first change replaced.
  - Once the last name is dropped, the recorded `complete` argv may differ from the plan by exactly `--not-imputed <staged path at the record's root>`, and by nothing else. The bundle must then declare no table, and the plan must name no `--not-imputed`, at any path.
  - The ordinary unforced release schedules no job after the drop, and the completion's receipt is kept. Its Snakemake history is kept unless the recovery case below clears it. Because the table was never in the completion's recorded input set, Snakemake's default triggers find nothing changed, whichever backend recorded the history and whichever profile is in force when the drop is published or recovered (`TestTheWorkflowSettlesAfterTheLastNamedDrop`). The Increment route itself writes no Snakemake history. When the ordinary release finishes an interrupted Increment publication, it clears the metadata of the records `release.publication_outputs` names, as it does for every publication (`release.finish_publication`, #195). That is the publication register's own entry. If the register record carries an earlier `post_additions` block (ADR 0044), the list also includes that register's inputs, `complete.json` among them. Their Snakemake metadata is then cleared too, but the producer record itself is kept. This selection predates #618, and the generated table adds no cleanup of its own. A forced run, and a changed input of the completion, still schedule it.
  - While a table remains, `build.yaml` must bind the bytes the last change left. A table restored or rebound under the same filename, or removed with no publication recording it, is refused as a recipe change.
  - An Increment that changes no declaration records nothing and leaves the evidence as it was, so later unrelated Increments keep it. A history with no evidence, an unrelated drop, a removed explicit `complete.options.not-imputed`, and a forced rebuild (whose register record has no `increments`) are compared exactly as before. The register's argv drift check is unchanged.

### CPRA reference inputs

For a 0.4.0 Store, declare `byte-genome` and `dbsnp` together in the applicable
`build.options` or `complete.options`. Each takes one non-empty path. The
recipe loader rejects duplicate pin keys before constructing the options map.
The runtime guard requires the pair and enabled validation for each scheduled
0.4.0 writer. Each phase's validation receives the two paths from its writer,
and both Steps list them as inputs. The workflow schedules the external reference paths
alongside the predecessor records for completion, Clumps and validation.
A release that completes its own Store must explicitly
declare the same two paths in both phases. A two-id child declares its own
`complete.options`. The engine checks the inputs against the published
parent's Reference Sequence and dbSNP provenance at completion.

Before staging, freeze the Byte Genome and its matching sidecar, the derived
dbSNP table and its provenance, and the ordinary and chromosome-specific LD
Stores the recipe names. Use the released engine to confirm the applicable
`variant_table.ref_alt`, `variant_table.indel_left_aligned`,
`variant_table.rsid_dbsnp`, and `clumps.reclump` validation results (#566).

### Retired: `builder.entrypoint`

The previous `builder.entrypoint: opengwasdb.layouts.dense.build_vcf:build_dense_from_vcf_manifest` named an internal module and function. It encoded the seam violation in the data model, and forced typed dispatch and per-layout adapters. Migration is mechanical: entry point to subcommand, one lookup table.

This also removes the "catalogue-routed" special case — `build-hybrid-from-catalogue` is another `command:` value, not another code path.

## Store identity passed to `opengwasdb`

```text
--store-id   <store_id>    OGS-00042
--release-id <store_id>    OGS-00042
```

An observed-only built store's `manifest.json` therefore reads
`store_id: OGS-00042, release_id: OGS-00042`. The Store Release has one
identifier and a store found on disk joins directly back to its registry record.
`plan()` does not read Store Family for any purpose. Reference Completion takes
only the child `--release-id` and preserves the source Store identity, as defined
by the upstream completion interface.

`ogstores.release_identity` allocates every `--release-id` (#627). A Build
Recipe that declares `release_revision: N` (a rebuild whose content may
change) passes `<store_id>-rN`, and `<store_id>-rN-completed` for the Store it
completes itself; no recipe option may pass a second `--release-id`. The
Store and Analysis IDs are kept, and a served `release_id` is never claimed
again (ADR 0045, amendment of 17 Dec 2026).

- **Agreement.** `register` holds the phase's Store to its plan: the
  Store-producing record ran with exactly the planned `--release-id`, and
  `opengwasdb info` reports that `release_id`, the Store id, the same id for a
  Hybrid's Dense Component, and, for a completion, the build phase's id as
  `provenance.source_release_id`. `observed.release_id` records the id `info`
  reported. The publication marker carries the staged Store's verified id and
  fingerprint, and recovery publishes the staged Store only while `info`
  still reports both. A corrected rebuild (one declaring `release_revision`)
  also binds the engine's digest of every byte (`info --content-digest`) to
  the marker, whatever made it, since the fingerprint misses a same-size
  change; it is refused under an engine without the digest. The digest reads
  every byte of the Store at register and again on recovery, so it costs one
  full read each time, as a gated completion's does; other publications keep
  the fingerprint alone. When a crash left the staged Store already renamed into
  place, recovery verifies the live Store against the marker in the same way
  before it moves anything else or writes any record, and otherwise stops,
  keeping the marker, the set-aside Store and the registry's record as they
  are.
- **Collision.** Before anything is replaced, `register`, `publish-rewrite`
  and an Increment refuse a `release_id` the Store has served: in the
  registered Validation Record (its `observed`, `rewrite`, `increments` and
  `post_additions` ids before any inference), as the live Store's own id at
  its canonical path whatever the registry's record says or lacks, in an
  archived one under `replaced/<UTC>/`, or as an archived Store's own id. A
  live Store `info` cannot name an id for, and an archive without a readable
  `validation.yaml`, refuse: missing history is never read as none. Under
  `--stage` the serving deployment's history counts too (below). An
  Increment, which identifies its live parent with the engine it records,
  is held to that answer rather than a second reading. There is no exception for unchanged
  content: the engine's fingerprint covers file sizes and metadata, not
  every byte. An in-place addition (ADR 0044) keeps its release's id, so its
  staged copy must report the published Store's.
- **Producer evidence.** `complete-hybrid` must apply the reference-N rule
  #587 rules (`release_identity.INTENDED_RULES`). The workflow's `get_steps`
  binds it and every later step of its phase to that rule
  (`release_identity.bind_evidence`), and each step records its evidence in
  its own record (`evidence`), taken from its own run, never from the Store
  or the validator:
  - The completion starts only under an engine the review receipt,
    `docs/data/reviewed-producers.json` (`release_identity.REVIEW_RECEIPT`),
    names for the rule. Each review there names one full engine commit, the
    rule, what was reviewed, and where its evidence can be read publicly, and
    is marked `confirmed` (`by`, `at` and `where`, the public comment holding
    the owner's confirmation); a review without that mark, as one prepared
    for the owner is, names no engine, and neither does the receipt holding
    it (`ogstores.engine.confirmation_problem`). The same mark holds each review in
    `docs/data/reviewed-resolvers.json`, where it is not part of the
    `sha256` an Increment records, so confirming a review moves nothing an
    Increment declared. A review of a new build is appended and names only
    the new pair, never shadowing one an Increment recorded. The
    receipt is read strictly, and one that is missing, not its schema's JSON,
    or holding an entry without a full commit or any evidence names no engine,
    so every gated completion refuses. `pixi.lock` says which engine runs,
    never which is reviewed: a pin move to an engine no review names refuses
    until its review is recorded, and so do opengwasdb `45ea0397`
    (#587's first merge), `2c068160` (#579's merge carrying the rule, without
    the digest) and `6d105a51` (the pin before #627). Today the lock follows
    #579's integration branch, at the merge the receipt records; it returns
    to `main` with #579's merge, after the release pin is reviewed. It also
    starts only when
    every planned input's content can be read. Its planned inputs, whether
    it completes its own Store or, as a two-id child (`derived_from`),
    another id's, are the
    published Store, the LD panel its `--ld-panel` names (the one path the
    `complete` options must pass it), the file of Analyses its
    `--not-imputed` leaves Observed-Only when one is declared
    (`CommandSpec.path_options`) or the bundle carries one (the staged
    `work/not_imputed.json`, #618), and its CPRA references: a Store's content
    is read through
    `opengwasdb info --content-digest` (`opengwasdb-store-content-sha256-v1`,
    every byte), any other input's from its own bytes, refusing links,
    special files and anything unreadable. Either refusal comes before the
    stale staged Store is cleaned up, so nothing is deleted.
  - After it succeeds, its inputs must read the same again, and its record
    states the rule, the engine its record ran, the planned and executed
    argv, the inputs' content and the staged Store's digest. Otherwise the
    step fails, keeping its output.
  - Each later step of the phase reads the staged Store's digest before it
    runs, and the content of its own planned inputs (the LD Stores
    `post.ld_stores` maps, the references it validates against, a variant
    list), refusing to start without either. It records what it received,
    what it left and those inputs, which must read the same after it
    succeeds. Every LD Store a step is given is one of its planned inputs;
    only CPRA recipes are scheduled on them (`reference_inputs`), so the
    dependency graph of other recipes is unchanged.

  `register` accepts the phase only on that chain, read against the plan
  (rule, command, argv and inputs are the plan's, never a record's): the
  producer's engine is reviewed, its inputs read the same now, each step
  received what the one before it left and its own inputs read the same
  now, and the staged Store's digest now is what the last step left. An LD
  panel or LD Store changed at the same path therefore refuses; a forced
  rerun of `complete` (`--forcerun` of its record, as `--config force=1`
  passes) completes again from the panel as it is. The digest then binds the publication marker,
  and recovery reads it again, since the fingerprint does not see a
  same-size byte change. The release preflight holds a staged Store to the
  stages that have succeeded, whatever any register record lists; with
  nothing staged there is nothing to reuse. A step record succeeded only
  with `success: true` and exit code 0, and failed with `success: false`;
  one that says neither plainly (`success: 1`, a boolean or missing exit
  code) refuses at register and at the preflight
  (`release_identity.record_succeeded`). The producer's engine is checked
  before its evidence, so a completion record from before the evidence
  existed, such as OGS-00011's under engine `45ea0397`, is refused for that
  engine, its argv matching the plan's notwithstanding, and its output is
  kept. An engine without the digest
  cannot evidence a Hybrid completion, which then refuses. Equal digests say that two snapshots hold the same bytes,
  not that the bytes are right: that is the validation's, and
  opengwas/opengwasdb#596's. Observed-Only builds, Dense completions,
  in-place additions and rewrites, which do not run through `get_steps`, are
  not bound.
- **Resume.** A `complete-dense` start record names its inputs' content as
  far as it can be read (`input_evidence(strict=False)`): a file's own
  bytes, and a Store's digest when the engine gives one, otherwise `null`.
  A resume refuses, keeping the checkpoint, when any input reads
  differently now, an input no longer read included. Under today's engine,
  then, a Dense resume checks its other inputs and resumes as before. A
  start record written before #627 names no inputs and is judged as before.
- **Lookup.** `release_identity.read_pinned` is a context manager: within
  its block it gives the live or archived Store a pinned `(store_id,
  release_id)` names, as `info` reports it, and the path is valid for that
  block only. The live Store wins; an archive an in-place addition replaced
  gives way to its later state; none, or two unrelated Stores, refuse. For
  the whole block it holds that Store's existing release lock
  (`paths.release_lock_path`) shared (`release.held_shared`), so no run,
  publication, Increment, rewrite or recovery of that Store, each of which
  takes it exclusively, can start; readers share it. Like every release
  lock it is tried, never waited for: a run holding it refuses the read,
  and a reader holding it makes that run refuse with "in progress". It takes
  no other lock and no other Store's, so the lock order (an Increment's
  private lock before the release lock) is unchanged. A pending
  `publication.json` or a `.backup` refuses the read, since a publication
  may be part-way; and if the Store's directory is not the one resolved when
  the block ends, what was read is refused. A Snakemake register job holds
  the same lock exclusively while it publishes
  (`release.held_for_registration`): run directly, it takes the lock itself,
  so a pinned read refuses it as "in progress"; under the entry point, which
  holds the lock for its whole run and passes it to Snakemake, the job
  checks that the lock is held and does not take it again, which would
  refuse itself. Only synthetic clients use it here; the API service's
  pinned lookup is downstream (ogdb-api#308).
- **Interrupted publication.** Recovery is manual and confined to the
  interrupted Store (ADR 0045, amendment of 17 Dec 2026): `complete_publication`
  for that Store id, which never touches another Store's files or the
  catalogue. While the replaced Store waits as `.backup` under its marker, a
  pin of the release it served is not read, and fails clearly; once recovered, it
  resolves to the archived Store. Another Store published meanwhile keeps its
  catalogue row, and the catalogue is rebuilt forward from the registry as
  it then stands: no version is rewound or removed.

The Release Bundle's source-natural `label` is display/provenance metadata, not
identity. The current `opengwasdb` CLI cannot populate the manifest's free-form
provenance mapping with it; [opengwasdb#181](https://github.com/opengwas/opengwasdb/issues/181)
tracks that upstream capability. Until it exists, the label stays in the Release
Bundle and generated views rather than being placed in either identity field.

## Phase A never writes `analyses.tsv`

> Anything that writes a column into `analyses.tsv` belongs to Phase B.

This settles where Ancestry Assignment and effect-scale/phenotype-SD estimation run: both produce shared-core columns -- `assigned_ancestry`, `ancestry_assignment_method`, `ancestry_prop_*` from the first; `original_sd`, `original_sd_method`, `stored_effect_scale` from the second -- so both run before acceptance, in Phase B.

Running them at build time would make Phase A mutate its own input, and the accepted bundle would stop being fixed input. It would also make the bundle stop determining the store: the same bundle built twice against a refreshed Ancestry Reference Panel would assign different ancestries. Frozen into `analyses.tsv` in Phase B, the assignment is checksummed, diffed in a pull request, and the build is a pure function of the bundle.

Effect-scale validation is additionally an *acceptance* decision rather than a build step. `finngen-r13/r13-pilot-20` is the worked case: effect-scale validation failed for `HEIGHT_IRN` (implied phenotype SD 0.665 against declared-standardised provenance) while the Store itself built and passed `opengwasdb validate`, and the pilot recorded a NO-GO. A check that can veto a release has to run before thirteen hours are spent, not after.

Store Release Build keeps a cheap residual role: `bundle.check()` asserts the shared required columns are present through `opengwasdb.model.analyses`, and `assigned_ancestry` is vocabulary-valid wherever it appears. That `assigned_ancestry` is present is Manifest Generation's own rule (`src/manifest_generation/generation_rules.py`, #250), which `bundle-check` runs beside the contract. Asserting presence is structural validation; recomputing the values is not.

The one thing Phase A writes is the **derived build manifest** under the artifact root (`work/analyses.tsv`), which drops `exclude_from_build` audit rows. It is not the bundle's `analyses.tsv` and it writes no column back into the bundle: the accepted input stays byte-identical, and the derived file is a projection of the registry's own selection decision, not a recomputation of Analytical Metadata (ADR 0025).

## `src/ogstores/` — the modules

The package is shared by both phases. Its module surfaces are `bundle.py`,
`plan.py`, `paths.py`, `manifest.py`, `run.py`, `index.py`, `register.py`,
`resources.py`, `runtime.py`, `release.py`, `readiness.py` and
`artifact_root_check.py`;
`_pdeath_supervisor.py` is an internal helper `run.py` uses to contain a
detached build's process group (ADR 0026).

### `bundle.py`

```python
@dataclass(frozen=True)
class Bundle:
    store_id: str
    root: Path              # stores/OGS-00042/
    release: dict           # release.yaml
    build: dict             # build.yaml
    analyses_path: Path
    validation: dict | None # validation.yaml, or None when absent

def load(store_id: str, registry_root: Path | str | None = None) -> Bundle: ...
def check(
    bundle: Bundle,
    previous_status: str | Bundle | None = None,
    registry_root: Path | str | None = None,
) -> list[str]: ...
def summarise(bundle: Bundle) -> dict[str, str | int]: ...
```

`check` covers registry-side facts only: required identity and provenance keys,
`store_id` matches the directory name and both YAML documents, ID format,
declared bundle files exist, checksum syntax, a `derived_from` resolves to a
registered Store Release, a `reference_completed` bundle without one declares
both its `build` and `complete` blocks, Release Status vocabulary and optional transitions,
and `analyses.tsv` parses via `opengwasdb.model.analyses.read_analyses`. It
delegates the Analysis schema rather than reimplementing it, including rejecting
every column named by the pinned upstream `RETIRED_ANALYSIS_COLUMNS` list. Three
registry-owned rules are checked on top of that delegation: every
non-empty `assigned_ancestry` must be one of the ancestry mixture's seven
super-population codes (a free-text Source Ancestry Label is not an Assigned
Ancestry), `n_cases`/`n_controls` must be blank on a non-case-control
Analysis rather than `0` (issue #133), and every row's `analysis_id` must match
`^[A-Za-z0-9][A-Za-z0-9._-]*$` so that the identifier the
[Analysis Catalog](../adr/0039-analysis-catalog.md) publishes as
`<store_id>:<analysis_id>` always splits on `:` into two parts and the id is a
usable filename (issue #319). The
rule covers every row of the Release Manifest, excluded rows included, because
`analysis_id` is also the resolver's per-Analysis filename. All three were silent-failure classes found
in the committed bundles; the checks make a reintroduction fail `bundle-check`
rather than a summary. `OGS-00001` and `OGS-00002` keep their `<probe>::<tissue>`
`analysis_id` values, which an accepted bundle may not be edited to remove
(ADR 0004); `check` reports them as a tolerated gap cited `#319` instead, the
same second channel the `#134` blank-value exemption uses. For BESD builds,
the non-empty `source_snapshot.besd_prefix` introduced by `908797f`, or the list
`besd_file_sets` (#742), is checked as frozen provenance metadata, but the referenced BESD files are not inspected.
An `artifacts` block is rejected: issue #126 made the artifact root deployment
configuration resolved by `paths.artifact_root()`, not part of a valid immutable
Release Bundle.

The return value is a list of every error found in one pass; an empty list means
the bundle is valid. Invalid or malformed bundle content is diagnostic data and
never makes `check` raise. It reads only files within Release Bundles (including
a registered parent needed for lineage resolution), never opens a Store, never
stats a source path, and never inspects any Release Artifact. The
`pixi run bundle-check` task discovers and checks every directory under
`stores/`, and CI runs that gate explicitly so a newly committed bundle cannot
bypass the contract. For an open Increment it also reads the Resolution
Receipts behind its rows, by their recorded sha256, and finds a receipt the
Work Root no longer holds in the Resolution Areas under the resolution root:
`--resolution-root`, else `OPENGWASDB_RESOLUTION_ROOT`, else `ogstores.yaml`.
Generation and `emit` (also `emit --increment --from`) look in the same Areas.
It refuses a candidate or accepted Store Release, and an open Increment, whose
rows were rendered under reviewed decisions (exclusions, scale, hits, direction)
that the release config has since changed; a built release and a published
Increment are history and are not compared. `pixi run publish-increment` and
`pixi run release` (and `release-dry`) run the same check first, through one gate
(`manifest_generation.render_gate`), before they hand over to
`ogstores.publish_increment` or `workflow/release.py` and before anything is
written or Snakemake starts: a decision made after acceptance, which changes no
accepted byte, is not published past, on a first build, a dry run, a staged retry
or `--config force=1` alike. A built release, which a forced rebuild rebuilds from
its own published rows, an Increment publication whose Store is already swapped,
and `--recover-publication` or `--resolve-snapshot` are handed over unchecked.
These checks need the Resolution Receipts. On a host with no resolution root at
all, as in CI, which has no `/data`, `bundle-check` does not run them: it prints an
`UNCHECKED` line naming them for each bundle and passes, since `emit`, the gate and
publication run them and refuse what they cannot check. Where the root exists, a
missing or altered receipt fails `bundle-check` as before.

`summarise` reads only the loaded bundle's `analyses.tsv` and derives admission
counts (manifest, admitted, excluded) plus first author, publication PMID,
tissue, context, assigned ancestry, sample size, and download source. Constants
remain verbatim, varying identifiers become `mixed (n)`, varying quantities
become `min-max`, and varying URLs become their common host/path prefix. A
missing column, an empty table, or any empty value renders as `NA`; zero is not
absence.

Admission is explicit (issue #217): `n_manifest` is every manifest row,
`n_admitted` the rows whose `exclude_from_build` is not `true`, and
`n_excluded` the rest, all parsed with the same strict classifier the build
manifest uses (`manifest.classify_exclusion`). `n_analyses` is the admitted
count -- a Store's membership -- so a derived view never presents an excluded
manifest row as a built Analysis. The index rule writes the result to
`summary.yaml` in every bundle and publishes the same values in the master
list. CI runs the rule and rejects any resulting dirty tree.

The summary does not fill a missing `source_url` from
`release.yaml:source_snapshot.besd_prefix`: `908797f` made that prefix frozen
BESD input provenance, not per-Analysis download metadata. Likewise,
`summary.yaml` is a registry review view, not an `opengwasdb` Store overview;
the `6092fee` rule that Ragged releases cannot generate `overview.html` remains
unchanged.

### `plan.py`

```python
@dataclass(frozen=True)
class Step:
    name: str               # build|complete|top-hits|rho|clump|overview|validate, or completion-<step>
    argv: list[str]
    inputs: list[Path]
    outputs: list[Path]
    phase: str = "build"    # "completion" for the second phase of a single-id release
    published_store_arg: int | None = None  # argv index naming the id's published Store

def plan(bundle: Bundle, artifact_root: Path | str | None = None) -> list[Step]: ...
```

A pure function that turns one release's `build.yaml` into the command lines needed to build it. Nothing more.

Given the `build.yaml` above it returns four `Step`s, each holding an argv plus the files that step reads and writes:

```python
[Step(name="build",    argv=["opengwasdb", "build-dense-vcf",
                             "/data/opengwasdb/stores-0.4.0/OGS-00042/work/analyses.tsv",
                             "/data/opengwasdb/stores-0.4.0/OGS-00042/store.opengwasdb",
                             "--store-id", "OGS-00042", "--release-id", "OGS-00042",
                             "--source-reader-capability", "opengwasdb.finngen-r13",
                             "--source-assembly", "hg38",
                             "--n-workers", "8", "--chunk-variants", "1000"], ...),
 Step(name="overview", argv=["opengwasdb", "regenerate-overview",  "<store>"], ...),
 Step(name="validate", argv=["opengwasdb", "validate",             "<store>",
                             "--format", "json", "--n-workers", "8"], ...)]
```

A Dense build plans no `top-hits` step: `build-dense-vcf` writes the Top-Hit Index inline, proven identical to the standalone rebuild (opengwasdb#312), so a declared `post.top_hits: true` is met by the build, as it is by completion (stores#357). A Ragged SSF release's `top_hits` still plans `build-ragged-top-hits`, and a Hybrid release declaring it is still refused. A Top-Hit Index is added to an existing Dense Store by running `opengwasdb build-dense-top-hits --n-workers N <store>` by hand, as before #357, because the release workflow refuses any re-run over a published release; a forced run is no substitute, since it rebuilds the Store. stores#357's criterion that an amendment on an existing Store still plans the standalone command is met that way. `top-hits` is a re-runnable post step (ADR 0034), so `amendment.py` never compares it. `top_hits` stays `true` or `false`, as `release_config.py` requires; any other value is refused.

Internally it is a lookup table -- `("dense", "observed_only")` to `build-dense-vcf`, `("ragged", "reference_completed")` to `complete-ragged` -- plus about fifteen lines per entry assembling positional arguments, plus a renderer turning `options` into flags without reading them.

It reads `build.yaml` and `release.yaml` and nothing else: no I/O beyond path construction, no store opened, no `analyses.tsv` row read. The artifact root is not one of those reads -- it is deployment configuration, resolved by the caller with `paths.artifact_root()` and passed in (issue #126). So it is deterministic and testable by string comparison, and it is the only place in this repository that knows how to invoke `opengwasdb` -- which is why the Snakefile's rules and the master list's `build_command` are two renderings of one thing and cannot disagree.

A Build Recipe may also declare an optional `variant_reference` pre-build stage for the Dense-VCF and Hybrid builders (issue #145). `plan()` then prepends an `extract-variant-reference` Step and appends the artifact to the build step's inputs. The declared destination must equal the build step's `--variant-reference` option -- the bounded path-equality exception in [ADR 0031](../adr/0031-pure-planning-runtime-artifact-existence.md), alongside validation worker forwarding in [ADR 0023's stores#358 amendment](../adr/0023-the-registry-store-seam-is-a-command-line.md) -- but whether the artifact already exists is a runtime fact the executor decides when the step runs, never the planner (ADR 0031, issue #147). One present artifact is not used as provided: one whose header names the routing column `source_keys`, which `extract-variant-reference` wrote before opengwasdb v0.6.0 renamed it `routed_source_keys` and began recording the lift's re-orientation in `reoriented_keys` (opengwas/opengwasdb#354). Every reader at that engine refuses such an artifact, so the executor refuses it first, with `UnmarkedVariantReferenceError` and a failed record, runs nothing and deletes nothing; deleting it lets the next run extract it again (ADR 0031's amendment). Since opengwas/opengwasdb#258 every single-pass build runs Pass 1's rsid harvest, even given a reference that names its own rsids, so an artifact extracted by `extract-variant-reference` pays Pass 1 twice: once to extract it and once in the build that reads it. Measured on OGS-00004 the harvest is about 13.5 of a 44 min build (~30 %), on OGS-00005 about 7 of 31 min.

The engine extractor now emits the versioned reference-first declaration
(marker v1, engine ADR 0079 §9; stores #472). The planner/executor preserve its
bytes; the engine reader refuses an unmarked indel in a supplied reference when
the build consumes it. SNV-only unmarked input remains usable. `provided` and
`extracted` record acquisition provenance, never proof of orientation. The
marker declares production semantics rather than independently verifying
biology. No stores orientation flag, second marker parser or automatic allele
swap is introduced. Legacy sorted bytes are never stamped in place; production
regeneration/replacement needs separate owner approval and receipts/backups.

A Build Recipe that binds a Column Map has `plan()` append `--column-map PATH|NAME` to the build commands that take it and to the `variant-reference` pre-stage, naming a carried map's copy staged under the artifact root, like the derived build manifest below (#292). `plan()` reads only the binding's recorded fields. The commands, the staging and the checksum contract are in [the release metadata schema](../release-metadata-schema.md#column-map-binding).

A Build Recipe may declare optional named `indexed_subsets` (stores #209). `plan()` then emits one `build-indexed-subset` Step per declaration, in declaration order, after the Store and its inline index steps exist and before `overview` and `validate`. Each Step is an ordinary `Step`, so `run.py` gives it the usual durable `records/indexed-subset-<name>.json`. `plan()` resolves nothing: the declaration records the maintained `resource_id`, the concrete `variant_list` path and the `reference_assembly`, and the release entry point verifies the maintained resource and the runtime capability before a build. A Ragged release rejects any declaration rather than silently dropping it. See "Indexed Variant Subsets" below and [ADR 0034](../adr/0034-indexed-variant-subsets-in-release-planning.md).

The two Ragged builders require `--association-coverage`, so `plan()` appends it, with the release's declared value from `release.yaml:association_coverage`, to every `build-ragged-ssf` and `build-ragged-besd` step (opengwas/opengwasdb#298, [ADR 0040](../adr/0040-association-coverage-is-declared-in-the-release-bundle.md)). It is one of the arguments the registry composes, like the two identity flags, and it comes before the rendered `options`. The value is never a Build Recipe option: `plan()` refuses a `build.options` key that renders the same flag, because ADR 0040 makes `release.yaml` the one declaration, and ADR 0004 makes a recipe change a new Store Release. A Dense or Hybrid build names no such flag — `gwas` is its default and the only value such a layout can carry, and `bundle.check()` refuses a Dense or Hybrid bundle declaring anything else — so their argv, and the records of Stores already published at those layouts, are unchanged. A completion reads its parent Store's coverage and names none.

Diffing `stores.tsv` after a `plan()` change shows the coverage in each Ragged `build_command`, and the golden-argv test in `tests/` shows it per step. A published Store is not rebuilt, and not refused, because of it: Snakemake's up-to-date decision for a step is its rule's own code, the planned input list and the record's mtime, none of which names a token of the argv, so a Ragged Store built and published before this argument existed stays up to date under the default rerun triggers (`tests/workflow/test_workflow.py`, `TestWorkflowKeepingAStorePublishedBefore341`).

Every builder requires `--admission-record DIR` and exits 2, writing nothing, without it (opengwas/opengwasdb#357, opengwasdb ADR 0072; #428). The directory is the build's Association Admission record: `admission.json`, which counts, for each Analysis in Manifest Row order, the source rows the build examined, admitted and dropped, by reason, and `dropped/`, which logs each dropped row by source key, except those a declared INFO or MAF filter dropped and agreeing duplicates it collapsed, which are only counted. So `plan()` appends `--admission-record <artifact-root>/<id>/store.opengwasdb.admission` (`paths.admission_record_path`) to every build-phase build step, after the identity and coverage flags and before the rendered `options`, for every builder it plans: `build-dense-vcf`, `build-hybrid`, `build-ragged-ssf` and `build-ragged-besd`. The planner knows no other builder, so it plans neither `build-dense` nor `build-hybrid-from-catalogue`. `build-ragged-ssf` is additionally given `--regions <artifact root>/<id>/work/sparse_regions.tsv`, after the Admission record and before the rendered `options`, when its bundle carries `sidecars/sparse_regions.tsv` (#459, opengwas/opengwasdb#430): the engine validates the table and keeps it in the Store as `regions.tsv`, which completion then reads with no flag of its own. The bundle's own file is not named, so the planned argv is the same from any checkout; `plan()` refuses a `build.options` key that renders the flag, and a bundle whose entry at that path is not a regular file -- or resolves outside the bundle through a linked directory -- is reported by `bundle.check()` and refused by `plan()`. A build command that takes no `--regions`, such as `build-ragged-besd`, is refused a bundle that carries a table rather than building a Store with no regions; a two-id completion plans no build and is given none. The path names the Store's final location, never the staged one. The builder has no default beside its destination because the destination here is `store.opengwasdb.partial`: publication renames only the Store, so a record beside it would stay behind as `store.opengwasdb.partial.admission`, beside no Store. `rewrite_argv_for_staging` stages only a token that resolves to the Store's own path, so the record's path reaches the builder as planned. It is a registry-composed argument like the coverage, so `plan()` refuses a `build.options` key that renders the same flag; the CLI would take the later value and move the record without the plan saying so. A completion writes no record (opengwasdb ADR 0072) and names none, so a completed Store's record is the one its Observed-Only build wrote. From opengwasdb v0.6.0 the record's rule set is `admission/11`, which adds two reasons a lifting `build-ragged-ssf` drops a row for, `lift_unmapped` and `lift_ambiguous` (opengwas/opengwasdb#386); a record without them reads as before. That build lifts a GRCh37 manifest row given the recipe options `chain-file` and `liftover-failure-threshold`, which `plan()` renders like any other, and its Store records `provenance.lift`.

**The record is kept with the step records, not published.** It is evidence of how the Store was built, like `records/`: it lives in the release's directory under the Artifact Root, outside `store.opengwasdb`, so publication never moves it, the Store Release does not contain it, and the Store's bytes and `format_version` do not depend on it. It is not copied into the published Store because that would change the Release's contents. `tools/relocate_store.py` moves the whole release directory, so the record moves with the Store and the records. A build that is not resumed discards whatever record it finds at that path and starts the record afresh (opengwasdb's `AdmissionRecord.open`). So a failed build, and the run that rebuilds after it, leave only the latest build's record. A forced run's snapshot and archive cover `records/`, `validation.yaml` and the Store, not this directory. A forced rebuild therefore replaces the record before it publishes. If it fails, the Store left published keeps the failed build's partial record: parts, and no `admission.json`. If it succeeds, the Store archived under `replaced/<UTC>/` has no record. Stores published before #428 have no record, and their `build` records name no `--admission-record`. They are not rebuilt: the amendment check and `register` both accept such a record, because the flag writes a side record and changes no Store data (ADR 0037, amended by #428; *The one amendment an accepted bundle allows*, below).

A `reference_completed` release with no `derived_from` completes its own Store under its id (ADR 0037), and `plan()` returns two phases, build then completion:

- **Build phase:** exactly what the same bundle plans as `observed_only` without its `complete` block: the same step names, argv and record names, ending in `register`. This is what lets a Store built before the bundle gained its `complete` block be completed without a rebuild (#305).
- **Completion phase:** `complete`, then the declared post steps in their usual order, then `completion-validate`, then `completion-observed-view-check`, ending in `completion-register`. `complete` reads the id's published Store and writes the id's Store path. Both are the same canonical token, so the Step's `published_store_arg` names the argument that is the published Store. `complete` passes `--release-id <id>-completed` and no `--store-id`: the completed manifest inherits its `store_id`, the id, from its source (opengwasdb ADR 0011). The completion command builds the Top-Hit Index inline, so `post.top_hits` plans no completion-phase step; `rho`, `overview` and each declared Indexed Variant Subset do, as `completion-rho`, `completion-overview` and `completion-indexed-subset-<name>`.

`completion-observed-view-check` is the Observed-View Check (opengwasdb `check-observed-view`, [ADR 0037](../adr/0037-reference-completion-replaces-its-store.md) Decision 2): `opengwasdb check-observed-view <published Store> <staged Store> --seed 20261021 --n-random 1000 --output <work dir>/observed-view-check.json`. Its first Store argument is the published one (`published_store_arg` 2), which staging leaves alone, and the second the staged one, rewritten to `.partial`. The seed is one fixed default for every release, the ADR's benchmark seed; there is no `build.yaml` option for it. The verdict is the command's stdout, so it is the step's record; the same JSON is written to `work/observed-view-check.json`, not to `records/`. A non-zero exit fails the step, so `completion-register` never runs and the Observed-Only Store is not touched: exit 1 (a mismatch) is reported with the failing counters and their counts and the path of the verdict, exit 2 (a refusal, which prints no verdict) as a refusal with the command's stderr. Every such message names the verdict's path, `<artifact root>/<id>/work/observed-view-check.json`; the counts include the axis ones (`parent_rows_unmapped`, `order_preserved`, `analyses_identical`), a counter the verdict holds as `null` is named `unchecked` (a part the check did not compare, which a runtime since opengwasdb#375 writes instead of 0; the reader takes either runtime's verdict), a Hybrid verdict's counters keep the name of the part that counted them (`dense.`, `overflow.`, `crossovers.`, opengwasdb#295; a crossover is a source Overflow association whose ALID becomes a Dense row on completion, opengwasdb#99), a failure of a part the message does not know is named without a count, and a stdout that holds no decodable verdict is reported as "verdict unreadable" with the reason and the start of stdout. Snakemake removes a failed job's record by contract, so a failed check leaves no record: its verdict is that file, and the fixed seed makes it exactly reproducible from the same staged Store. The evidence of a swap is the passing check's record: `completion-register` refuses to publish without it, and archives a copy of it with the swap (below). A runtime without the command refuses a release that completes its own Store before anything is written (`resources.verify_observed_view_check_for_releases`, called from the entry point's dry run and run and from the Snakefile's `onstart`, as the Indexed Variant Subset guard is), naming the command and the runtime pin.

Every completion-phase record name differs from every build-phase one, so both phases' records stay in `records/` once the completed Store replaces the Observed-Only Store. The first step keeps the name `complete`, so `register` still accepts a `complete-dense-resume` substitution for it. Dense, Hybrid and Ragged releases are all planned this way. A Hybrid release's completion phase is a Dense one's with `complete-hybrid` in place of `complete-dense`: a declared Indexed Variant Subset is built on the completed Dense Component, and the check is the same step with the same argv, since `check-observed-view` reads the layout from the two Stores (opengwasdb#295). A Ragged release's completion phase is `complete-ragged`, `completion-validate` and the check. Neither command is given the regions: the build recorded them in the Store as `regions.tsv`, completion reads that file, and the completed Store carries it forward (#459, opengwas/opengwasdb#430). The check therefore compares a pair that both know their regions, and fails any row completion added outside them. `complete-ragged` builds the Top-Hit Index inline and writes the format-0.2.0 `by_variant` index, which `validate` audits, so neither has a step of its own, and a Ragged Store has no overview and no Indexed Variant Subsets. Its check samples whole Analyses rather than chunk-rows and rebuilds each one's retained regions from the LD panel, so the step also passes `--ld-panel` and `--ancestry` with the `complete` block's values, rendered as `complete` renders them, before `--output` (opengwasdb#296). `plan()` refuses a Ragged bundle whose `complete` options leave either out, naming it (`CommandSpec.check_options`). The check refuses a Ragged pair without the panel, so a check that cannot verify the regions is never planned to gate the swap. Neither command needs the ancestry, which `complete-ragged` defaults to `EUR` and the check reads from the completed Store; the registry requires it declared so that a silent default cannot complete a non-EUR Store against the wrong panel, and the check then cross-checks it against the completed Store's record. The check compares observed SE exactly. From opengwasdb `v0.6.2`, `complete-ragged` codes SE stored as `int8_residual` against the source's `se_coefficients`, so observed SE comes through completion exactly (opengwas/opengwasdb#301); before it, completion refit that model, which on real data moved observed SE, and such a Store failed the check. A two-id child (`derived_from`) plans exactly as before. The goldens are `tests/plan/golden/OGS-00003-single-id-completed.json`, OGS-00003's recipe with a `complete` block, whose build phase is OGS-00003's own golden, `OGS-00011-single-id-completed.json`, OGS-00011's Hybrid recipe with a `complete-hybrid` block, and `OGS-00006-single-id-completed.json`, OGS-00006's Ragged recipe with a `complete-ragged` block.

This is the entire adapter layer. It replaces `workflow/phase.py`, `workflow/model.py`, `release_plan.py`, `release_manifest.py`, `metadata_resolution.py` and `catalogue_coverage.py` (~4,100 lines on PR #105).

`paths.py` also names the derived build manifest. The `analyses` token — positional for Dense/Hybrid/Ragged-SSF and the `--analyses` flag for Ragged BESD — resolves to `<artifact-root>/<store_id>/work/analyses.tsv`, and the step's declared `inputs` name it too, so the workflow builds the manifest before the builder runs. The bundle's own `analyses.tsv` never appears in a build argv. Completion (`complete-*`) commands consume only a parent Store and take no analyses manifest.

### `manifest.py`

```python
def materialise_build_manifest(source_path, manifest_path, sidecar_path) -> BuildManifestResult: ...
def build_manifest_is_current(source_path, manifest_path, sidecar_path) -> bool: ...
```

Materialises the derived build manifest: it reads the bundle's `analyses.tsv`, drops every row whose `exclude_from_build` is `true`, preserves every other column and the surviving row order, re-densifies `analysis_index` `0..n-1` when that column exists, and writes the manifest and its exclusion-audit sidecar atomically. It fails loudly on a malformed exclusion value, an all-excluded or header-only manifest, or a missing `analysis_id` column. Per ADR 0025 the registry enforces this decision here rather than teaching `opengwasdb` a registry-only audit column; the Snakefile calls this module and carries no filtering logic itself.

`build_manifest_is_current` says whether materialising the bundle's `analyses.tsv` would give the manifest and sidecar already on disk, writing nothing. It compares the manifest's bytes (line endings included) and the sidecar's parsed content, except the two paths the sidecar records (`source_manifest`, `build_manifest`), which name where the files lie, not what they hold. A missing output or a source that cannot be materialised is not current.

### `paths.py`

Artifact layout as pure functions of the store ID. No other module constructs an artifact path. `artifact_root()` resolves the deployment root from configuration -- workflow override, `OPENGWASDB_ARTIFACT_ROOT`, the tracked `ogstores.yaml`, then the built-in default -- and every path builder takes that root as an argument (issue #126).

### `run.py`

Executes one `Step`: `execute_step()` runs the argv, captures
stdout/stderr/timing/exit status, writes `records/<step>.json`, and enforces the
two safety rules below; `run_step()` and `run_plan()` drive one and many steps.
It does not read the step's output back, interpret it, or re-validate it.

### `index.py`

Renders the generated views. `generate_index()` discovers every valid bundle
under `stores/`, writes each bundle's `summary.yaml`, regenerates `stores.tsv`
and `STORES.md`, and refreshes the tracked `stores/by-label/` symlink tree (and
the artifact-side `by-label/` tree when an artifact root is configured). It
reads git, `analyses.tsv`, and `validation.yaml`, never a Store or a Release
Artifact: it resolves the artifact root only to render derived paths
(`store_uri` from `paths.store_path()`, `build_command` from `plan()`), so the
two renderings cannot drift (ADRs 0022, 0030).

### `register.py`

`register_release()` assembles `validation.yaml` from the step records plus the
`opengwasdb validate` verdict, compares each record's executed argv against
`plan()`'s planned argv, harvests the observed measurements, and publishes the
staged Store. It is the only writer of `validation.yaml` (issues #119, #135;
ADR 0023). The observed measurements are read from the `build` or `complete`
step's stdout JSON under the keys opengwasdb prints there: `format_version`,
`n_variants`, `n_analyses`, `n_associations`, `association_coverage` and
`reference_assembly`. A key the step does not print is recorded as `null`,
except `format_version`, which `register` then reads from the published Store
with `opengwasdb info --format json`, through `ogstores.store_info.store_info`
(lifted out of readiness; a step's report wins; a failed `info`, or no Store
directory to read, leaves `null` and records the reason in `register.json` as
`format_version_unread`, #512);
nothing else is read from the Store or its `manifest.json`, and `register` never
derives `n_associations` from `n_variants × n_analyses`, which counts matrix
cells rather than associations (#322). A key present with a malformed value is
refused rather than recorded as `null`: `n_associations` must be a non-negative
integer that is not a bool, and `association_coverage` and
`reference_assembly` must be non-empty strings. Publication is one recoverable transaction: `publication.json` is
written first, and `complete_publication()` finishes it, now or after a crash
(see Safety, #195).

### `release.py`

The supported operator entry point, run by `pixi run release` and
`pixi run release-dry` through `workflow/release.py` (#195). It allowlists
options, and around one Snakemake run it does four things: it completes
pending publications, refuses unsafe runs, snapshots what a forced run may
replace, and settles the run. A named, unforced, published release whose
recipe declares post steps its records lack is handed to `post_additions.py`
instead of Snakemake. See Safety.

### `publish_rewrite.py`

Publishes a Store Release that `opengwasdb rewrite-release` staged beside the
published one (#533, ADR 0043), run by `pixi run publish-rewrite`. It records
the operator's run of the rewrite as a step, runs the planned `validate` step on
the staged release, and publishes it through `register.complete_publication`.
See Safety, *Publishing a rewritten release*.

### `recomplete.py`

Completes a published Dense or Hybrid release again from its own observed associations, with no rebuild from source ([ADR 0037](../adr/0037-reference-completion-replaces-its-store.md), amendment for stores#665). `recomplete(store_id, registry_root=, artifact_root=, lock=, dry_run=, start_afresh=)`; the caller holds the release's run lock, as `main` does. See Safety, *Completing a completed release again*.

### `post_additions.py`

Adds the post steps a published Store's recipe declares and its records lack
(`top-hits`, `rho`, `clump`, and the declared `overview` with them) to that
Store in place, with no rebuild (#528, ADR 0044), for `pixi run release <ID>`.
It stages a reflink copy, runs the steps and `validate` there, and publishes it
through `staged_publication`. Its `current()` is the one check, shared with the
Snakefile, that a release it published is up to date. See Safety, *Adding
missing post steps to a published Store*.

### `publish_correction.py` and `correction_review.py`

Publishes a same-ID correction the owner accepted, staged beside the published
Store (#626, #619, ADR 0045's amendment of 17 Dec 2026), run by
`pixi run publish-correction`. `correction_review` reads every release in the
correction's lineage once through `opengwasdb info --fingerprint
--analysis-map`, the candidate with `--content-digest`, and holds each
Analysis map to the one its source, drop list and Increment manifest give.
It then holds the Release Bundle to the physical release by id. The route
validates the candidate and publishes it through `staged_publication`. It
never imports the in-memory rehearsal, `correction.py`. See Safety,
*Publishing an accepted same-ID correction*. The same route publishes a
release `opengwasdb rescale-effects` wrote, reviewed without reading a plane
(`correction_review.review_rescale`, `rescale_row_errors`, `read_back`): see
*Publishing an accepted effect-scale correction*.

### `staged_publication.py`

The publication lifecycle `publish_rewrite.py`, `post_additions.py` and
`publish_correction.py` share (#533, #528, #626): snapshot `records/`, stage the candidate at `.partial`, run the
mode's work, write `publication.json`, finish it. Its rollback undoes the
staging, keeps the mode's evidence in `work/` and restores `records/`, shielded
from Ctrl-C and SIGTERM. `Interrupted` names the state an interruption left.
`republication()` is the shared record envelope: the Validation Record, the
register record and the marker, from `register`'s builders. Each mode keeps its
own staging and verdict policy.

### `amendment.py`

The one amendment an accepted Release Bundle allows (ADR 0037, #305).
`refuse_changed_bundles()` refuses a run of a bundle that completes its own
Store when it no longer plans the Store its release published, and names what
changed. `published_store_changes()` is the one walk of the published phases
both use; `bundle_changes()` applies it to a bundle that completes its own
Store, and `post_additions.py` to every bundle. See Safety, *The one amendment an accepted bundle allows*.

### `resources.py` and `runtime.py`

The run-time counterparts to the pure planner. `resources.py` verifies a
declared Indexed Variant Subset's maintained variant list against its
`resource_id` declaration, and re-hashes a bundle's carried Column Map against
the Build Recipe's binding (#292; [the checksum contract](../release-metadata-schema.md#column-map-binding)). `runtime.py` (stores#218) is the pre-write runtime
guard: it proves the resolved `opengwasdb` is the tracked pin (from the
executable's own install metadata, failing closed on an unprovable identity),
provides every subcommand the *scheduled steps* name, and can complete each
parent a scheduled `complete` job consumes -- where a same-run `build`/`complete`
of that parent makes the stale on-disk artifact irrelevant. Both are called by
the entry point before the snapshot and by the Snakefile's `onstart` for a
direct `snakemake` run. See [the release runtime](../runtime.md).

## Safety

**Tracked outputs are record files, not store directories.** Snakemake handles directory outputs poorly, and a half-written store must never satisfy a rule.

**Staged release transaction lifecycle.** A release executes entirely against `store.opengwasdb.partial` across all steps: `build` or `complete` creates `store.opengwasdb.partial`, and every mutating post-step (`top-hits`, `rho`, `overview`) as well as `validate` operates directly on that staged `.partial` path. Only upon successful terminal validation/finalization is `store.opengwasdb.partial` published (atomically renamed) to the final `store.opengwasdb` path. If any step fails or is interrupted, `store.opengwasdb.partial` is retained for debugging or resumption, and any pre-existing final Store and `validation.yaml` remain completely untouched without needing whole-Store copying. `force=True` replacement applies only at this terminal publication moment. A release that completes its own Store (ADR 0037) stages its completion the same way: `complete` reads the published `store.opengwasdb` and writes `store.opengwasdb.partial`, and its post steps run there. Its planned argv names the same canonical token twice, so `rewrite_argv_for_staging` leaves the argument the Step marks as the published Store (`published_store_arg`) alone, requires it to be that token exactly, and rewrites the one other match. Any other step with two matching tokens is still refused as ambiguous. `register`'s drift check holds the marked argument to its planned token: a record whose published-Store argument names the staged path is drift, because the step read its own staged Store.

**The supported entry point** (#195, review round 1 of #196). Releases run through `pixi run release` and `pixi run release-dry`. Both are `workflow/release.py`, which runs `ogstores.release`. It wraps one Snakemake run in a guard that no Snakemake option can switch off, in five stages:

1. **Recovery.** It takes the run lock of each release it was asked for (below), then completes any publication a crash left half done (`publication.json`, below). A release whose lock another live run holds is left alone. It also puts back or archives any `store.opengwasdb.backup` left by `run.publish_store(force=True)`. This happens before any refusal, so a refusal never blocks recovery.
2. **Preflight.** A requested release whose bundle completes its own Store and no longer plans the Store it published is refused first, beyond the one amendment ADR 0037 allows (below). A requested release holding a leftover records snapshot is refused next, before the dry run, so an operator sees that refusal and its resolutions rather than the `IncompleteFilesException` the leftover would cause. A Snakemake dry run then lists the jobs, and the lock of every scheduled release is taken. The guard refuses a published release that would be rebuilt, unless it was named with `--config force=1` or every job scheduled for it completes its own published Observed-Only Store (below). It also refuses a release holding a leftover records snapshot, until an operator resolves it. Nothing has been written when either refusal happens. If no job is scheduled, it stops there without starting Snakemake.
3. **Snapshot.** For each forced, published release, `records/` is copied to `records.before-force-<UTC>/`, keeping mtimes.
4. **The run.** One Snakemake run, with `--config release_run=<UTC>` naming this run, and so any snapshot it took. Under that token a register job publishes but leaves `publication.json` in place.
5. **Settlement.** Each publication the run left is finished (`release.finish_publication`). Steps a killed job did not reach are completed. Snakemake's mark that a killed register job's output is incomplete is cleared. Only then is the marker removed. Then a failed run's snapshots are put back as `records/`, and a successful run's are archived.

**Only buildable bundles are built** (#247). Before any of the stages above, a registered release named as a target whose Release Status is not buildable (see *Buildable statuses*) is refused, before any lock is taken or anything is written; an unregistered id still gets the Snakefile's "Unknown Store Release ID" guidance. The refusal names the status and, for a candidate, how to accept it. `all`, and an invocation naming no release, means every registered release that is buildable; the entry point lists each one it leaves out, with the reason, and so does `--dry-run`. A named child can schedule its unbuilt parent, so once the dry run lists the jobs, every scheduled release is checked the same way, before the snapshot or any build work.

The entry point accepts only release ids or `all`, `--config key=value`, `--cores`, `--dry-run`, `--keep-going`, `--rerun-incomplete`, `--stage`, `--resolve-snapshot restore|delete` and `--recover-publication` (below). Anything else is refused before anything is written, including `--no-hooks`, `--touch`, `--forceall`, `--nolock`, `--ignore-incomplete` and `--snakefile`. `release_run` is reserved for the entry point. `--dry-run` writes nothing: it prints Snakemake's plan and what the guard would do.

**Two runs never touch one release at once** (review round 3 of #196). Each run holds an exclusive `fcntl.flock` on `<artifact-root>/.release-locks/<ID>.lock` for every release it touches, from recovery through settlement. `--resolve-snapshot` holds it too. The lock is per release, not per artifact root, because a release build can run for hours, and one lock per root would stop every other release meanwhile. Locks are only ever tried, never waited for, so two runs cannot deadlock. The lock file holds its holder's pid. It lives outside the release's own directory, so taking it never changes a file of a release that a refused run promises it left alone.

While another live run holds a release's lock, any run of that release is refused with "a run of `<ID>` is in progress (pid …)", and so is `--resolve-snapshot`. Recovery never completes or removes another live run's marker. The lock is passed to Snakemake's supervisor, so it stays held while Snakemake lives. The kernel drops it when every holder has died, SIGKILL included, and that is exactly what tells a live run from a dead one's leftovers. So the leftover-snapshot refusal, which asks an operator to resolve the snapshot, is given only when the lock is free. `--dry-run` reports a live run's holder without taking or writing anything.

**An interrupted run settles** (review round 3 of #196). The entry point runs Snakemake and its jobs in their own session, led by `run.py`'s parent-death supervisor (ADR 0026), so nothing outlives the entry point. On Ctrl-C or SIGTERM, the entry point ignores further interrupts and stops Snakemake, in three steps:
1. One SIGINT to the session, as a terminal's Ctrl-C would send, puts Snakemake in cancel mode, so it schedules nothing more.
2. A running job does not stop on that: a job process runs its `run:` block in a worker thread and waits for it, and a step's command runs in its own supervised session. So after two seconds the job processes, never Snakemake itself, are SIGKILLed, and their step supervisors kill the commands.
3. Snakemake, its jobs failed, exits on its own and releases its own lock.

Snakemake's own handling of SIGTERM would wait for running jobs to finish, which can take hours. The entry point then settles the run as failed. Any publication that had begun is completed. Otherwise the snapshot is restored as `records/`, byte for byte, and Snakemake's incomplete marks on the restored records are cleared, as `--resolve-snapshot` does. Settlement ignores further interrupts, and the exit code is 128 plus the signal: 130 for SIGINT, 143 for SIGTERM. The release is then exactly as it was before the forced run.

**Running `snakemake` directly bypasses the entry point.** The Snakefile keeps its checks as defence in depth, in its `onstart` hook. It refuses a run that would build a bundle whose Release Status is not buildable (#247), and its `all` target expands only to buildable bundles. It refuses a run of a bundle that completes its own Store and no longer plans the Store it published, unless the release holds the entry point's force-transaction snapshot. It refuses a run that would rebuild a published release, unless the release holds that snapshot or every job scheduled for it completes its own published Observed-Only Store. `--no-hooks` disables those checks (the `all` target still expands only to buildable bundles), and a direct run gets no recovery, snapshot, restore or settlement.

**Why the check runs before any job.** A fresh checkout used to be enough to rebuild a published release by accident: every bundle file was then newer than the records beside its published Store, so Snakemake scheduled the whole chain again. `build_manifest` no longer reruns on an `analyses.tsv` with unchanged content (#339), but any other source newer than its record (a source file, a changed `analyses.tsv`) still does. Without the refusal, that run rebuilt into `.partial`, rewrote the release's `work/` and `records/`, and only then failed at publication. The check cannot run inside a job, because Snakemake deletes a job's existing outputs before running it. Two kinds of run are unaffected, because neither schedules a job for the published release: re-running an up-to-date release, and building a new Reference-Completed child of an up-to-date published parent. A third is let through: completing a release's own published Observed-Only Store (below).

**Completing a published Observed-Only Store** (#305, ADR 0037). Completion-phase jobs over a release's own published Observed-Only Store are its next step, not a rebuild, so they run without `--config force=1`. Which Store is published is read from records, never from the Store (ADR 0023). `records/register.json` without `records/completion-register.json` says the build phase has published and the completion phase has not. A job is the record it writes (`run.job_record`): its step's, its phase's register's, or none for `build_manifest`. A release is let through (`run.completing_own_stores`) only when it completes its own Store (`Bundle.completes_own_store`), its records say so, and every job scheduled for it writes a record of its plan's completion phase. Any build-phase job over a published Store, `build_manifest`, a build-phase step and the build phase's `register` included, is refused as before, with the same message. The same rule covers a completion interrupted in an earlier run and a Store published before its bundle declared completion.

An interrupted Dense completion resumes rather than restarts, and so does a 0.4.0 Hybrid one (#627, below); a 0.3 `complete-hybrid` and `complete-ragged` keep no checkpoint, so such an interrupted Hybrid or Ragged completion starts again from the published Observed-Only Store. Snakemake reruns the missing or incomplete completion-phase record, as it reruns any step. `complete-dense` keeps a checkpoint beside the staged Store it writes, `<ID>/.store.opengwasdb.partial.checkpoint`, and refuses to start while one exists. Before `run.execute_step` starts a fresh `complete-dense`, it records the step's planned argv, atomically, in `<ID>/work/complete.started.json` (`paths.completion_start_path`), and it removes that record once a completion finishes. When the checkpoint exists, `execute_step` runs `opengwasdb complete-dense-resume <checkpoint>` in place of the planned `complete-dense` (`run.resume_argv_for_completion`), passing on a planned `--n-workers`, but only if the recorded argv is the one planned now. A different plan is refused, naming its changed tokens; so is a checkpoint with no record, which this workflow did not start, or an older one did. The record also names the engine commit that started the completion, and a resume under another one is refused naming both (#253). A record written before the engine was recorded names none: its checkpoint resumes only when every step record of the completion's phase names one engine and that engine is the one installed, and is otherwise refused, naming the engines the records name and the installed one (#410). A refused resume writes nothing, so the interrupted run's records, the start record and the checkpoint stay as they were, and installing the right engine afterwards still resumes it (`run.ResumeRefusedError`). That holds at `run.execute_step`, but not through `pixi run release` for a checkpoint whose start record names no engine: Snakemake removes the interrupted run's `records/complete.json`, so the phase has no step record naming an engine, and such a checkpoint is refused whatever engine is installed. `--config force=1` discards it. None existed when #410 landed. A completion step's own `--n-workers`, rendered from `complete.options` as every option is, sizes three pools of the engine's completion (opengwasdb#321): the LD-block pool, the checkpoint-merge pool and the write pool, in which a Dense row band is coded and written in one pass (a Ragged completion's write pool assembles its Analyses and writes the CSR); completion's output does not depend on it, and its default is one worker. The completion command receives this option verbatim; validation reuses and checks the declared count under [ADR 0023's stores#358 amendment](../adr/0023-the-registry-store-seam-is-a-command-line.md). Resuming a checkpoint is the one step that continues another engine's output; every other step, a `complete-dense` started afresh included, may run under a newer engine than wrote the phase's earlier records. Either refusal runs nothing, keeps the checkpoint, and says that `--config force=1` discards it. Only stores' own planned argv is compared, so no `opengwasdb` option, checkpoint key or default is restated here (ADR 0023). `register` accepts the substitution and records `resumed: true`. Nothing but a forced run discards a checkpoint, a planned `--overwrite` included: a forced run's preflight removes the checkpoint and its record, because it rebuilds the Store the checkpoint was computed from, and then rebuilds both phases.

A 0.4.0 `complete-hybrid` keeps its checkpoint in the same place and refuses a fresh start while it stands, naming `complete-hybrid-resume` (#569 in the engine). `run.execute_step` records its start as it records a Dense one, and when the checkpoint exists runs `opengwasdb complete-hybrid-resume <checkpoint>` in place of the planned `complete-hybrid`, passing on a planned `--n-workers` (#627). It does so only when the start record holds the argv planned now, and so the `--release-id` it was started under; names the engine installed now; and records the input content read now (`release_identity.require_same_inputs`). For a gated rule (`release_identity.INTENDED_RULES`), the engine that started it is held to the review receipt too, so a checkpoint 45ea0397 started is refused. A start record that names no engine is refused, as is any other mismatch. Each refusal runs nothing, keeps the checkpoint and start record, and offers no `force`, which would rebuild a release whose identity is pinned. The resumed record keeps the producer evidence a fresh one does, and a later step may run under a newer engine. This uses the pinned engine's `complete-hybrid-resume`, which finishes the Dense pass from its checkpointed blocks and then remakes the Hybrid's later phases. Resuming those phases without replaying them is the engine's #594, a matter of cost, not of correctness.

A gated Hybrid completion's output is reused only on a verified receipt, which lasts until Snakemake has recorded its step (#627). An engine's exit alone authorises nothing: its inputs may have changed while it ran, and restoring them must not make its output acceptable. Once the engine exits 0, `run.execute_step` runs the step's own checks (`release_identity.producer_evidence`: the inputs read again and compared with the start's reading, then the staged Store digested). Only when they pass does it add the verified receipt to the start record (`verified`: the exit code, whether its checkpoint is gone, its argv, times, output and engine, and the step's evidence, the output digest included), atomically, before the success record. A rejected check, or one stopped before it finished, writes no receipt. The start record is not removed with the success record: a job whose worker dies after the step returned is failed by Snakemake, which removes the job's output, `complete.json`, so the start record is then the only evidence of what made the staged Store. Snakemake starts the phase's next job only once it has recorded `complete`, so that next gated step removes it. A non-gated completion's start record still goes with its success record. A run stopped before its record, or whose record Snakemake removed, leaves a staged Store, no checkpoint and no `complete` record; Snakemake reruns `complete`, and the engine would refuse its existing destination. So under the Snakefile (`resume`), a gated `complete` that finds a staged Store and no checkpoint is decided by the start record alone (`run._retry_after_engine_exit`): the plan's argv, the engine installed now (also reviewed for the rule) and the input content read now must be what it records. With a receipt, the receipt must say the engine exited 0 having removed its checkpoint, name the engine that started it, and bind the rule, engine, plan, argv and the inputs just read; the staged Store is then digested and must be the output the receipt verified. It is then recorded as the step's, with the receipt's evidence, without running the engine again or reading the inputs a second time, and the record says so in its `stderr`. Without a receipt, whatever the exit was (a rejected or unfinished check, or an `exited` entry an earlier version wrote after the exit alone), the output is not evidenced: it is renamed aside, kept, as `store.opengwasdb.partial.set-aside-<UTC>`, and the completion starts afresh from the same plan, so under the same `--release-id`. Anything else, including a staged Store changed after verification, a receipt that does not bind its checks, and a staged Store with no start record (a finished completion rerun by `--forcerun`), is refused: nothing is run, moved or deleted, and the message names the staged Store for its operator to move aside. The inputs a fresh gated start has just read strictly are the ones its start record keeps, so the parent Store and references are read once before the engine starts; a resume compares that same reading with its checkpoint's start record (`resume_argv_for_completion(inputs=...)`), so it reads them once too.

The engine renames its destination into place before it removes its checkpoint recursively, so a gated completion stopped between the two leaves both, the checkpoint whole or in part (its `build_params.json` may still read while its panel attestation, `panel-read-version`, is gone and blocks remain), and both the engine's resume (its staging refuses the destination, and it refuses a checkpoint missing its attestation) and a fresh start (the checkpoint) would refuse. Nothing stores reads says whether what is left is intact; the engine owns checkpoint validity (ADR 0023), and stores invents no test of it. A gated `complete` that finds both, resumed or not, is held to its start record first, as above (`run._retry_over_committed_destination`): any difference refuses, with the staged Store and checkpoint where they are. Verified, both are renamed aside and kept, as `store.opengwasdb.partial.set-aside-<UTC>` and `.store.opengwasdb.partial.checkpoint.set-aside-<UTC>`, and the completion starts again from the same plan, so under the same `--release-id`. The checkpoint is renamed first and that rename made durable before the staged Store follows: a retry stopped between the two leaves only the staged Store, with no checkpoint and no receipt, which the next retry sets aside and starts again as above, never resuming what is left of the checkpoint. A set-aside name a retry in the same second has already taken gains `-2`, `-3` and so on; nothing is renamed over. A checkpoint with no staged Store beside it is an ordinary interruption and is resumed as before, its engine judging it; one the engine refuses stays where it is. Nothing is deleted or overwritten.

The start record holds an unfinished gated attempt for as long as it lasts, whatever is left of its staged Store and checkpoint (#627 review). A run stopped once the record was written and before its engine launched, or a retry stopped once it had set its staged Store, or its staged Store and checkpoint, aside (both retries above), leaves the record and neither path. A gated `complete` that finds no checkpoint is held to a start record it finds before anything replaces it (`run._require_unfinished_attempt_as_now`): the plan's argv, and so the `--release-id`; the engine installed now, reviewed for the rule; and the input content just read. A difference refuses, with the start record and every set-aside copy kept, and the message says to put back what the record names to continue the attempt under its release id, or, for a deliberate change, to move the start record aside, kept. A forced run's preflight discards it as before. A record whose verified receipt says plainly that its engine finished (the test `_retry_after_engine_exit` applies before it adopts an output) belongs to a finished attempt: no retry sets a verified output aside, so with none left its operator has moved it, and the start is fresh, as before. An unreadable record refuses. The inputs are read once, as for any gated start. A checkpoint alone is held to the record by the resume, as above.

A post step that writes the staged Store in place, Rho (`completion-rho`) or Clumps (`completion-clump`), keeps no copy of what it received, and nothing restores one (#627 review). Stopped part-way, it leaves bytes that are neither what the step before it left nor what it would have left. Snakemake removes a failed job's record; a job killed after its record was written and before Snakemake acknowledged it leaves the record marked incomplete, and `--rerun-incomplete` schedules the step again. Either way the next run refuses the bytes before any job reads or writes them (`run.refuse_unevidenced_outputs`, from the entry point's preflight or the Snakefile's `onstart`), because both drop the records the run will write again, as its dry run or DAG scheduled them (`rerun`), and hold the staged Store to the last stage the run keeps; so is a finished step that its inputs' mtimes schedule again, such as Clumps after its LD Store was touched. `register` refuses them too (`release_identity.require_sequence_evidence`), as it does a chain in which a later step received other content than the one before it left. A finished gated `complete` scheduled again once the first post step has removed its start record (an input such as a two-id child's dbSNP directory newer than its record, or the record marked incomplete) is refused by the same check before the records the run rewrites are dropped (`release_identity.require_producer_receipt_kept`): Snakemake removes a job's output before the job runs, and the success record is then the only evidence of what made the staged Store, which `complete` cannot make again over it. While the start record is left it holds that evidence, and the retry continues from it as above; a forced run, and a record that says it failed, are not affected. The refusal gives the same manual route, the record kept. Nothing is run, moved or deleted, and no step continues from them. Each of these refusals names the staged Store and the manual route (`release_identity._manual_recovery`): recovery is confined to the Store (ADR 0045, amendment of 17 Dec 2026), and its operator moves aside, kept, the staged Store and every record of the completion phase still on disk, as the message lists them: `records/complete.json` and each `records/completion-*.json` left (Rho's, when Rho ran before the stopped Clumps, as in OGS-00011), and the completion's start record, `work/complete.started.json`, when one is left. A Rho record left in place would let the next run skip Rho and clump a Store that is not there; a start record left in place would be replaced by the fresh start, losing the evidence of what made the set-aside Store. The build phase's records and the inputs stay, so the next run makes the completion again from its plan and the same inputs, under the same release id, which was never registered. A copy before every post step would change the storage policy, and is not made.

A direct `snakemake` run holds a staged gated completion to the same evidence as the entry point's preflight before its first job (`run.refuse_unevidenced_outputs` in `onstart`, #627): each stage it would reuse must still be the evidenced one, its inputs' content included. Steps Snakemake will run again are not held to their old records. Under the entry point the preflight has just done this, with the records its dry run scheduled dropped (`release.scheduled_records`, passed to `run.prepare_release_run` as `rerun`). Snakemake plans the run again when it starts, and that schedule can differ from the dry run's: an LD Store touched in between schedules Clumps again over a Store it has already clumped. So the entry point hands its run what its preflight checked, release by release: one digest per scheduled release of its records, bound to the run's stamp (`run.preflighted_schedule`, in `OGSTORES_PREFLIGHTED_SCHEDULE`). `onstart` (`run.refuse_unevidenced_schedule`) compares each release's records in its own DAG with them. A release with the same records under the same `release_run` is not checked again, whatever another release's jobs did, so an unchanged staged Store and its inputs are read once. A release whose jobs changed, every release when there is no hand-off, and every release of a direct run are checked as they are, before any job reads or writes a staged Store; a release the run forces is exempt when it holds the run's records snapshot (`run.forced_by_transaction`), as the preflight exempts it. A hand-off longer than 64 KiB (`run.PREFLIGHTED_SCHEDULE_MAX`, about a thousand releases) is not passed, and `onstart` checks every release. A changed schedule whose stages are still evidenced runs, and `onstart` says it checked again; one that would rewrite a stage the staged Store already holds is refused with the manual route above, the staged bytes and every record kept.

**Completing a completed release again** (ADR 0037, amendment for stores#665). `pixi run recomplete <id>` runs outside Snakemake, under the release's run lock:

1. *Preflight, before anything is written.* The release must be Dense or Hybrid, complete its own Store and have published that completion. The live Store must be the registered release at the current format. The recipe must declare a `release_revision` whose completed id has never been served, and its build steps and membership must match the published records in all but the build's `--release-id` (`amendment.observed_data_changes`). The locked engine must provide `extract-observed` and, for a gated completion, be a reviewed producer. A pending publication, a leftover snapshot or `.partial`, a staged deployment, and a release with an Increment, a correction or a rewrite are refused.
2. *Work under `work/recompletion/`* (`paths.recompletion_root`), a private Artifact Root on the release's own filesystem. `extract-observed` writes the live Store's observed associations as the build phase's release; `extraction-check` (`check-observed-view`) must pass before that Store is put in place; then the completion phase runs as `plan` gives it for that root. The live Store is only read.
3. *Publish.* The records are held to the plan and `register.verify_publishable`, the staged Store is renamed to the release's own `.partial`, and `staged_publication.publish` commits it. The replaced Store, its records and its Validation Record go to `replaced/<UTC>/`. The private root is then removed.

A failed or interrupted run is resumed by the same command, from its first unfinished step, or from the checkpoint of a Hybrid build or of the completion. A step that writes the completed Store in place (Rho, Clumps, an Indexed Variant Subset, the overview) runs over a copy kept until it succeeds, so one stopped part-way starts again from the Store it received. `recompletion.json` holds the plan, the engine and the source release's fingerprint, and a run that differs in any is refused; `--start-afresh` discards the attempt. `--dry-run` makes the same checks, prints the steps and writes nothing. A publication interrupted after its marker is finished by `pixi run release <id> --recover-publication`, as any corrected rebuild's. Publication clears Snakemake's metadata for the replaced records, since the recipe may name other references; a later correction or rewrite carries the `recompletion` block forward.

**Building it again from source without withdrawing it** (ADR 0037, amendment for opengwas/opengwasdb#367). `pixi run recomplete <id> --from-source` replaces step 2's extraction with the recipe's planned build phase, run in the same private root, for a repair that changes the observed associations. The recipe's build steps and membership may then differ from the published records. A stopped Hybrid build that keeps a checkpoint (`checkpoint: true`) continues from it (`build-hybrid --resume`), and `--dry-run` says so beforehand. The engine refuses the checkpoint if a parameter, the build manifest or a reference changed since it was written; the command refuses it if a study file did (by its change time), or if the host crashed within ten minutes of the fold or the Dense bands being recorded as written, whose files the engine does not check and a crash could have lost. A restart after an orderly shutdown is not a crash. The engine also refuses a build killed part-way through writing the Dense bands, or while finishing the Store after them, which then needs `--start-afresh`. A build killed outright, by a reboot say, leaves the release it was writing beside its checkpoint instead of in it, so the command first moves it there. The command refuses, deleting nothing, where that release is missing or is not the only one, and where the build finished its Store but the run was stopped before recording it. Only `--start-afresh` discards what an attempt saved. A build with no checkpoint, every Dense one included, starts again whole. Every record of both phases is replaced, `records/register.json` included, and the build manifest and Admission record move beside the published Store once it is in place. `--hold`, with or without `--from-source`, stops before step 3 and prints where the finished Store is, for a comparison with the live one; the same command without it publishes that Store.

**The amendment an accepted bundle allows** (#305, ADR 0037). An accepted Release Bundle may change in exactly two ways, and neither changes its membership. An `observed_only` bundle may gain a `complete` block and switch to `completion_state: reference_completed`, which this section covers. And observations about the built Store may be recorded into its Validation Record's `observed` block (#502; see the schema's `validation.yaml` section). The first amendment is how a Store published before its bundle declared completion is completed under its id. Before any job runs, `amendment.refuse_changed_bundles` holds a bundle that now completes its own Store (`Bundle.completes_own_store`), and whose build phase has published, to the Store it published. The baseline is the published release's records, never its Store, and only what made that Store:
- once the build phase has published (`records/register.json`), its Store-writing steps, `variant-reference` if planned and `build`, must be the steps its register record registered (its `inputs`), each planned with the argv its own record planned (`planned_argv`, which `register` held the executed argv to). One difference is tolerated, and only this one (#341, ADR 0040): a recorded argv that names no `--association-coverage` matches a planned argv that differs by the declaration-derived `--association-coverage <release.yaml value>` pair alone, because a Store published before that flag existed would otherwise be refused the completion #224 wants for it, for a reason that is not a rebuild. A recorded argv that names a coverage -- another value included -- is compared whole, as is every other token. A second difference is tolerated on the same terms (#428, ADR 0037 amended): a recorded argv that is the plan without its composed `--admission-record <artifact-root>/<id>/store.opengwasdb.admission` pair, at the record's own root, matches (`plan.planned_before_admission_record`), and so does one without that pair and the coverage pair both, for a Ragged record that predates #341 too. The flag names where the builder writes its Admission record, beside the Store; it changes no Store data, and every Store published before #428 has a `build` record that names none. A recorded argv that names an Admission record, at any path, is compared whole. The manifest the bundle's `analyses.tsv` makes now must be byte-for-byte the one the Store was built from, `work/analyses.tsv`, and must exclude the same Analyses (`work/analyses.exclusions.json`). Neither published file is optional: a missing derived build manifest, and an exclusion audit sidecar that is missing, unreadable, or does not list its dropped Analyses by `analysis_id`, are each refused as a membership that cannot be compared, naming the file, never read as no exclusions. Only a missing register record means a phase has not published: one that exists but is not a readable JSON object is refused as a phase that cannot be compared, naming it, and so is such a step record;
- once the completion phase has published (`records/completion-register.json`), the same holds for its `complete`.
- a published phase whose register record lists `records/rewrite-release.json` or carries a `rewrite` block (a release `publish-rewrite` published, ADR 0043, #527) is held to both: the `rewrite-release` record must exist, be readable and name this Store, and the Store-writing steps are still compared to the records of the release the conversion converted, because that release's `build` record is the Store's data lineage and the rewrite is not a build. A phase that lists one without the other, or whose record is missing, unreadable or for another Store, is refused.
- a conversion whose register record's `rewrite.deviations` lists `variant_table.indel_order` is refused while its completion phase has not published: its indels may be spelt sorted, and completing it can duplicate a deletion under two ALIDs. The remedy is a rebuild from source (the owner's 25 Nov 2026 decision, OGS-00016 stays Observed-Only). A conversion with no such deviation completes. Both references to the rewrite, `rewrite.record` and the `inputs` entry, must identify this Store's own `rewrite-release` record (a relocated artifact root is allowed); a `rewrite: null`, a block without `record`, or an input naming another Store's record refuses.

Post steps (`top-hits`, `rho`, `clump`, `indexed-subset-<name>`, `overview`, `validate`, and their completion-phase counterparts) are re-runnable in-place additions (ADR 0034, opengwasdb ADR 0061), so a new declaration, or a planner that has changed their argv since, is not refused. Observed-only and two-id releases are not checked: they behave as before #305. Nothing enforces accepted-bundle immutability of `release.yaml`'s prose and provenance, for any bundle; review does. Gaining a `complete` block passes, because the build phase plans what the bundle planned as `observed_only`. A record names the artifact root it was written under (`record_path`), and the bundle is planned under that root for the comparison, so a release copied to another root still matches. The refusal lists each change:
- a step's changed tokens, with their flag, `` `--min-cor 0.0` became `--min-cor 0.5` ``;
- a Store-writing step planned but not published, or published but no longer planned;
- each Analysis added, removed, changed (naming its columns), newly excluded or no longer excluded.

It ends "Nothing was written". `--config force=1` keeps its meaning, so a forced release is not checked: a forced run may rebuild a named release from its bundle as it now stands. The entry point checks the requested releases and their `derived_from` parents before it takes any lock. A release another live run holds is not checked then, because that run may be rewriting its records. It is checked once this run holds its lock, before recovery or the dry run, or the run is refused as in progress; no entry-point run succeeds, "nothing to be done" included, without checking every such release it touches. A dry run names a release it could not check for that reason. The Snakefile's `onstart` checks the scheduled releases. So the entry point always refuses a changed bundle, but a direct `snakemake` run refuses it only when it schedules a job: one with nothing to schedule never reaches `onstart` and writes nothing, and, like every direct run, it has none of the entry point's recovery or settlement either.

**Replacing a published release** (decided in review on 7 Oct 2026):

```sh
pixi run release OGS-00005 --config force=1
```

Force reaches only the release ids named as targets. A published release scheduled only as a dependency, or through `all`, is still refused. The register job runs in a subprocess that re-parses the Snakefile, so it cannot see the targets. It replaces a published Store only when `release_run` names a snapshot that release holds, and only the entry point creates one.

**Publication is one recoverable transaction.** Once `register` has verified every record and assembled the new Validation Record, it writes `publication.json` beside the Store. The marker records the whole outcome: the archive, the snapshot, what becomes of a replaced Store (`replaced_store`: `archive` or `delete`), the new `validation.yaml` text, `register.json`, and for a replacement the replaced Validation Record. `complete_publication` then carries out the steps below. Each step checks what is already done, so a later run can repeat it safely:

1. For a replacement, the old Store is set aside as `.backup`.
2. The staged Store is renamed into place.
3. A forced run renames the old Store into `replaced/<UTC>/` (the snapshot's `<UTC>`). A completion phase deletes it instead (`replaced_store: delete`, below): it renames it into its archive as `store.opengwasdb.deleting`, in one step, then removes that tree. Removing a tree is not atomic, so a crash part-way leaves a tree under that name, and the next run removes the rest. An archive with neither that tree nor a `.backup` means the deletion is done.
4. The snapshot moves into the archive as `records/`. A completion phase has no snapshot; a copy of the replaced release's `records/register.json` is written to the archive's `records/` instead (below), and when it deleted the Store, a copy of the passing `records/completion-observed-view-check.json` too.
5. The replaced Validation Record is written into the archive. It is a copy, because the bundle's file is rewritten in place, and git keeps it.
6. The new `validation.yaml` and the phase's register record are written: `records/register.json`, or `records/completion-register.json` for a completion phase. The marker's `register_record` names which.
7. The marker is removed, last. Under the entry point the register job does not remove it (`finalize=False`). The entry point does, in `finish_publication`, once Snakemake has finished the job and any mark that a killed job left `register.json` incomplete is cleared with `snakemake --cleanup-metadata`. A direct `register_release()` removes its own marker.

A crash between any two steps, up to and including the marker's removal, therefore leaves either the marker or a release that is already consistent with no Snakemake mark outstanding. The next entry-point run finishes a pending marker before anything else. If only the register job dies, the same run's settlement finishes it. A state that fits no step, such as neither a Store nor a staged Store, raises `PublicationError` and keeps the marker for an operator. The new record's `replaced.archive`, and `register.json`'s `replaced_archive`, say where the archive is. A first publication uses the same marker, without the archive steps. A marker written before #309 has no `replaced_store`. A crash may have left one, so it is still read, and it archives, as it did when it was written.

**A release that completes its own Store is published twice** (ADR 0037). Its build phase's `register` publishes the Observed-Only Store exactly as any release's does. Its completion phase's `register`, `register_release(..., phase="completion")`, then replaces that Store through the same transaction, with four differences from a forced run:
- it needs no `force`: replacing the Store its build phase published is what it is for;
- it takes no records snapshot. Its records are named apart from the build phase's (`plan.py` above), so a failed or interrupted completion leaves the build phase's records untouched and the Observed-Only Store published. A snapshot would be restored on failure and throw away a part-finished completion's records. The next unforced run resumes it (*Completing a published Observed-Only Store*, below);
- its archive stamp is its own: this second's `<UTC>`, suffixed `-2`, `-3`, ... when that archive already exists, because a forced run replaces twice, once per phase, possibly within one second. The archive holds a copy of the replaced release's `records/register.json` and of the passing `records/completion-observed-view-check.json` under `records/`, and the replaced Validation Record. The originals stay in `records/` with the other records;
- it deletes the Store it replaces once the completed Store is published, rather than archiving it (ADR 0037, Decision 3, #309): the completed Store holds everything the replaced one held, so steady state keeps one copy, 33 GB less for UKB-B. So it publishes only over a passing Observed-View Check. Before it writes the marker, `register` reads `records/completion-observed-view-check.json` and takes the first JSON object on its stdout as the verdict (a step's output may be captured twice). No record, a stdout that holds no verdict, and any `passed` but `true` are each refused, naming the record, and nothing is changed. This is beside the rule that every planned step's record shows success. A forced run's completion phase archives the Store it replaces, as every forced replacement does. Its build phase's publication has already moved the run's snapshot into `replaced/<release_run>/`, so `register.forced_completion` reads the build phase's `records/register.json`: the run forced the release when that record's `replaced_archive` names this run's archive, and did not when it is null or another run's. Nor did it when the record has no `replaced_archive`: `register` has written the field since #195, so such a record predates #195, and a forced run would have rewritten it. Every Store published before #195 has one, and completing it under its own id (#305) meets it. A record that exists but is not a readable JSON object, and a `replaced_archive` that is neither a path nor null, are refused, naming the record, and nothing is changed: read as unforced, either would delete a Store a forced run archives.

Both phases run in one entry-point run, so the completion phase starts while the build phase's marker still stands: the entry point removes it only after Snakemake's last job. The completion phase's first step, `complete`, therefore finishes that publication itself, marker last, before it stages anything (`register.finish_build_phase_publication`, called from `run.execute_step` for a step that reads the published Store). A staged Store beside a pending first publication is a state `complete_publication` refuses, so it must never arise. This is safe at that point: `complete` consumes `records/register.json`, so Snakemake has already recorded the build phase's register job complete, and no mark that it is incomplete is outstanding. A crash before the marker is removed leaves it, with nothing staged, and the next run's recovery finishes it as any other. A pending publication of the completion phase itself is refused there, as everywhere.

**Publishing a rewritten release** (#533, [ADR 0043](../adr/0043-a-rewritten-release-is-published-through-the-registry.md)). `opengwasdb rewrite-release` derives a 0.3.0 release from a published 0.2.x one and stages it beside it, outside any run of this workflow; with `--convert-legacy` it converts a 0.2.0-0.2.2 Dense release and records what it cannot fix as deviations, by validator rule name. One command publishes it:

```sh
pixi run publish-rewrite OGS-00015 \
    --staged /data/opengwasdb/stores/OGS-00015/store.opengwasdb.0.3.0 \
    --evidence <run>/logs/convert/OGS-00015
```

`--evidence` names the operator's record of the rewrite, six files beside one another: `<prefix>.cmd` (the command, optionally followed by ` (budget <N>s)`), `.log` (its stdout and stderr), `.time` (its `/usr/bin/time -v` report), `.start` and `.end` (UTC times), and `.exit` (its exit code). Under the release's run lock (`ReleaseLocks`), `ogstores.publish_rewrite`:

1. finishes a pending publication of a rewrite (`complete_publication`), refusing another run's marker, which `pixi run release <ID>` finishes because it also clears Snakemake's incomplete marks; and does nothing when the staged path is gone and the publishing phase's register record names it as the rewrite of the Store now published (the same `release_id`, by `opengwasdb info`);
2. refuses, writing nothing:
   - a staged path that is missing, is not a directory of its own beside the published Store, or is one of the transaction's names (`.partial`, `.backup`);
   - a leftover records snapshot, named first with its remedy (`pixi run release <ID> --resolve-snapshot restore`, then moving a `.partial` release back to the staged path), so a `.partial` beside it cannot hide it; then a leftover `.partial` or `.backup`, an unfinished completion's checkpoint (`.store.opengwasdb.partial.checkpoint`) or `work/complete.started.json`, which a forced run's preflight would discard;
   - no published Store;
   - evidence that is not UTF-8, is not one shell command, does not show `rewrite-release` reading this published Store and writing this staged path, exited other than 0, or whose timed command or exit status disagrees with `.cmd` and `.exit`;
   - a published Store directory or publishing-phase register record modified after the evidence's `.start`: the release at the source path may not be the one the rewrite read;
   - an engine executable whose install names no exact commit, or whose `direct_url.json` was written after `.start` (`engine.executable_install_record`): `info` names no writer, so the install must be the one that ran;
   - a staged or published release whose `store_id`, as `opengwasdb info --format json` reports it, is not the bundle's; a staged release that is not `REQUIRED_FORMAT_VERSION` (0.3.0); a published one not of the 0.2 series; the same `release_id`; and any of those fields absent;
   - a publishing-phase register record that cannot be read or names no `inputs`;
   - a runtime that `runtime.verify_runtime_for_releases` refuses for the validate step, as `pixi run release` would;
3. copies `records/` to a forced run's snapshot (`run.snapshot_records`, the copy alone; a copy that fails removes its hidden `.records.before-force-<UTC>.copying` and leaves nothing to resolve), renames the staged release to `store.opengwasdb.partial`, writes `records/rewrite-release.json` from the evidence, and runs the Build Recipe's planned validate step for the publishing phase (`validate`, or `completion-validate` for a release that completed its own Store) through `run.execute_step`. `rewrite-release.json` is a `run.StepResult`. Its `argv` is the command, and `opengwasdb_rev` and `opengwasdb_version` come from that executable's install. Its `stdout` is the log. It adds `peak_rss_kb`, `budget_seconds`, `log_path` and `evidence`, the paths of the six files;
4. refuses a validate step that did not exit 0, naming its errors, and any warning that is neither a recorded deviation nor carried. A deviation is accepted only from a `--convert-legacy` rewrite, only under `variant_table.indel_order`, `variant_table.lifted_contig`, `variant_table.source_alid` or `side_tables.se_exceptions_rounded`, and only when its message ends in the note the engine appends to a recorded deviation (`[a deviation recorded by ogdb rewrite-release --convert-legacy, which converted this release from format_version <v> (release <id>); a rebuild from source fixes it]`); a 0.2.3 rewrite accepts none. A warning is carried when the replaced Validation Record's `warnings` holds the same message, as exact text (a 0.2.x record keeps no rule or target; every warning a 0.3.0 rewrite can emit names its subject, except `variant_table.lifted_contig`'s "N not judged", which carries only a count); a deviation rule is never carried; each recorded copy accepts one finding, so a changed text, or a warning the record lacks, is refused (the owner's 25 Nov 2026 ruling, ADR 0043). **Named legacy warnings** (the owner's 28 Nov 2026 ruling, posted at opengwasdb-stores#563 issuecomment-7243082291, `publish_rewrite.LEGACY_WARNINGS`, pinned by a test): on a release built before the rule existed, a rewrite also accepts, with no copy in the replaced record, exactly `effect_consistency.unchecked` (opengwasdb#510), `completion.ld_panel_unrecorded` (opengwasdb#327) and `hybrid.overflow_associated` (opengwasdb#257), and no other new warning. The registry reads a Store only through `info` and `validate` (ADR 0023), so "built before" is the engine's own test, which `validate` ran on the staged release: the five `effect_consistency*` columns all absent (a rewrite keeps them absent), the four #327 panel fields all absent from `provenance.completion`. `hybrid.overflow_associated` cannot be tested on the release (`format_version` did not move with #257, and an older release cannot be told apart); it rests on the route's source being a 0.2-series release, written before #257, and is otherwise accepted only through the list. The replaced record's engine version is used for none of the three: no released engine version marks #510, #327 or #257. Each accepted warning is recorded in the Validation Record's `rewrite.legacy_warnings` with its `rule`, `ticket`, `status` (`legacy, accepted`), `why`, `decided_by` and `message`; a republication accepts only the rules its publication recorded there. The rules are read from `findings`. A rule's finding that no deviation records can be a plain warning (`variant_table.lifted_contig`'s "not judged"), so the rule alone does not make it the record's. The registry does not read `provenance.converted_from` (ADR 0023). Any failure before the marker exists (a refusal, an error, Ctrl-C, SIGTERM) moves the staged release back, copies this call's validate record byte for byte to `work/publish-rewrite-refused-<UTC>-validate.json` when there is one (any failure to copy it is only noted), and, whatever that raised, restores `records/` from the snapshot. The published Store and `validation.yaml` are not touched;
5. writes `publication.json` with `replaced_store: archive` and the snapshot (`register.begin_publication`, through `staged_publication.republication`, from the builders `register_release` uses), and calls `complete_publication`. Steps 3 to 5, and the rollback in step 4, are `staged_publication.publish`, which `post_additions.py` shares. From the marker on, nothing is undone: a failure leaves it for the next call to finish. Its seven steps above archive the old Store, its records and its Validation Record under `replaced/<UTC>/`.

The register record written is the publishing phase's: `completion-register` when `records/completion-register.json` exists, `register` otherwise. Its `inputs` are the replaced record's with `records/rewrite-release.json` added, so the amendment check above still finds the Store-writing steps that made the data. It carries the Validation Record's `rewrite` block. A killed run (SIGKILL, host crash) before the marker leaves the snapshot and the `.partial` release; the next call refuses and names the remedy, `--resolve-snapshot restore` and moving `.partial` back to the staged path.

**Publishing an accepted same-ID correction** (#626, #619, [ADR 0045](../adr/0045-increment-bundles-add-and-remove-analyses-under-one-store-id.md), amendment of 17 Dec 2026). A correction replaces Analyses inside a published Store under their own ids, through one or more `opengwasdb splice-release` links from the Store's completed release. The owner accepts the result, a release staged beside the Store, and one command publishes it:

```sh
pixi run publish-correction OGS-00011 \
    --staged /data/opengwasdb/stores-0.4.0/OGS-00011/store.opengwasdb.correction \
    --acceptance <reviewed>/correction-acceptance.yaml
```

The acceptance record (`ogstores-correction-acceptance-v1`, read strictly by `correction_review.load_acceptance`) names the owner's approval (who, when, where), the reason, and every release by `release_id` and fingerprint. That means the registered release the registry's Validation Record names (`registered`), the live parent, the intermediate completion, each link's source and Increment, and the candidate with its content digest. It also lists each link's Increment manifest, drop list and `splice-release` JSON report by path and sha256, with the `--prove-only` report (`prove_only`) of a link whose proof was deferred, the other proof files by sha256, the validator warnings and skips the owner accepted by exact message or rule, and the erratum text. `unrecorded_exclusions` names any reviewed opt-out of per-variant N that the release keeps in its data but does not record (below).

One command, `opengwasdb info <release> --format json --fingerprint --analysis-map`, with `--content-digest` for the candidate only, reads each release once, in parallel (`store_info`). It returns the release's identity, provenance and lineage, its fingerprint, and its Analysis map: every Analysis id at its physical `analysis_index`. The engine refuses a map whose count disagrees with the manifest's own counts, so a truncated map never reaches the review. `correction_review.review` never checks a map against itself. Each map is held to the one expected from inputs the engine did not produce:

- the intermediate's map equals the live parent's, and its `provenance.source_release_id` is the parent;
- each link's Increment map equals its accepted manifest's ids, in `analysis_index` order;
- each link's output, the candidate last, equals its source's map with the drop list's ids removed and the Increment's appended. A drop the source does not hold, or an added id the source keeps without dropping it, is refused;
- each link drops and adds the same ids, and the candidate holds exactly the live parent's Analyses: a correction replaces Analyses under their own ids only, and any other change of membership is an ordinary Increment (ADR 0045 §2). A link that drops A1 and adds B1 is refused;
- each output's last `provenance.lineage` entry names that link's source and Increment, by id and fingerprint, its dropped and added ids, and the count after;
- each link has a successful full engine proof bound to it (`correction_review.proof_errors`). Its splice report names that splice: the output's `release_id`, the source's id and fingerprint, the Increment's id, the drops and the additions. Its proof covers every Analysis the link keeps (`kept_analyses` is the source's count less the drops) and every one it adds, refuses no id, and finds no difference in the answer proof, and validate reports no error. A proof the splice deferred (`--defer-proof`: the report or the output's lineage entry says `deferred`) stands only through a `--prove-only` report of the same release that names the same splice and passes the same checks. OGS-00011's two links proved inline: 2,882 kept and 435 added, then 3,314 kept and 3 added;
- the candidate keeps the Store id and the parent's `format_version`, has a fresh `release_id`, and its digest is the accepted one.

The live parent is bound to the registry by fingerprint, not by id (`correction_review.registered_parent`). The registered release is the one the registry's record names, with the fingerprint the acceptance binds: a record written before #627 states none. The live parent is either that release with that fingerprint, or its engine lineage reaches that id, with exactly that fingerprint, through steps that keep every Analysis. The second is OGS-00011's: the registered 8 Dec build `OGS-00011` (3,140 files, `d8a15e55…`) was repaired in place on 13 Dec into `OGS-00011-n-20261213T143225Z` (3,391 files, `9c26b2a8…`) without a new record. It is recorded as a named deviation with both full fingerprints, and the erratum states it (owner, 25 Dec 2026).

A refusal names the count, the missing and extra ids and the first index differences. On OGS-00011's 3,317-Analysis candidate the reads take about 190 s, of which 186 s is the candidate's digest of 193 GB. The other releases take 3 to 8 s each.

`correction_review.bundle_agreement` then holds the registry's Release Bundle to the physical release by id:

- every active `analyses.tsv` row is a physical Analysis, and every physical Analysis has one active row;
- the bundle passes its contract, `bundle.check`, which holds its sidecars to `analyses.tsv` row by row, and `exclusions.tsv` names no physical Analysis;
- each reviewed opt-out of per-variant N (`sample_size_column_exclusion_reason`) is the one the release records in `provenance.sample_size.excluded`, byte for byte. A bundle that predates the column, as OGS-00009's does, stands only where neither the release nor the acceptance records an opt-out, and the review notes it; the column is never added to a published bundle.

The one exception is an `unrecorded_exclusions` entry. It is accepted only when all of these hold:

- the bundle row carries its reason and reviewed `sample_size`;
- the release records no opt-out for it;
- the release stores no per-variant N for it: the Analysis is in neither `provenance.sample_size.analyses` nor `sample_size_repair.flagged`;
- the release's own row keeps that `sample_size`.

The release's own `analyses.tsv` is read once for the facts `info` does not report. Given it, each active row's `sample_size_kind`, `sample_size`, `n_cases` and `n_controls` must equal the release's. The build decides `sample_size_scope`, so a difference there is reported in the Validation Record's `correction.reconciled`, counted by value. The Analysis Catalog takes the release's value (#618).

It is returned as a named deviation in the Validation Record's `correction.deviations`, never passed silently.

Under the release's run lock, `publish_correction` then works in this order:

1. It refuses leftovers as every staged publication does: a `.partial`, a marker, a `.backup`, a records snapshot, or a completion checkpoint or start record. It also refuses a staged path that is not beside the Store, proof files that changed, a review or bundle refusal, a `release_id` the Store has served, and a runtime that does not match the replaced phase's. A refusal writes nothing, and gives the staged files their owner's write bit back.
2. Before the review digests the candidate, it seals it (`release_identity.seal`): every regular file is made read-only, and every entry's inode, size, mode and change time is recorded. The kernel moves an entry's change time on any write, truncation, chmod, link or rename, and no unprivileged process can set it back. The seal records the write bits it took from each file, and only those are given back: on a refusal after the seal, and, through the marker's `sealed` (`Seal.marker_spec()`: the commonest bits and the files that differ), after publication or recovery. A file that was already read-only stays so. A refusal before the seal changes no mode, so a path refused as not a staged release (the live Store, say) keeps every mode it had (#619 review 2).
3. It snapshots `records/`, renames the candidate to `.partial`, and writes the `correction` step record. It derives the build manifest and exclusion audit from the bundle again, as the manifest job does, into `work/correction-<UTC>/`, with each live file's sha256 before and after.
4. It runs the completion phase's planned `validate` step on `.partial`. It refuses any error, any warning the owner did not accept by its exact message, and any skipped check the owner did not accept by its rule.
5. It publishes through `register.complete_publication`, passing its seal. The Validation Record and the completion register record carry a `correction` block with the acceptance, the review summary, the deviations, the carried warnings, `producer: correction`, and the sha256 of the two new `work/` files. The register record's `inputs` are the `correction` record and the validate record: the correction is the completion phase's producer, not the replaced build phase's records. The marker carries the candidate's `release_id`, fingerprint and content digest, marked as a correction, with `sealed` and the staged `work/` files (`correction_work`).

Its own run does not digest the candidate a second time (#619 review: 193 GB read twice, about 190 s). `release_identity.verify_sealed` reads the engine's identity again and checks the seal in place of the digest. Any entry written, added, removed or re-moded since the seal refuses, including a same-size write that the fingerprint cannot see. Operator recovery has no seal and reads the digest again (`verify_staged`). Once the new Store is in place, either way, its files get their owner's write bit back. The staged `work/` files then replace the live ones, after the old ones are copied into the archive's `work/`. Each live file is the old one, the new one (done), or neither, which fits no step and is refused.

After publication, ordinary operations see the correction as the completion phase's producer:
- `amendment` compares no `complete` argv for a phase whose register record names the correction (`corrected_by`), and holds the `work/` files to the sha256 the correction recorded;
- the Snakefile's completion register consumes the `correction` record, `ancient`, while `amendment.correction_current` holds. So `release-dry` schedules nothing of the phase, and the build's manifest edge is `ancient` as after an Increment. A forced run (`--config force=1`, a corrected rebuild that declares `release_revision`) schedules everything as before;
- an ordinary Increment's preflight (`publish-increment --dry-run`) reads the corrected `work/` files and completion register record.
- a post step the Build Recipe declares after the correction is new work (#619 review 2). The `correction` record lists the post steps the candidate holds (`post_steps`: the Rho Matrix, the Clumps, each Indexed Variant Subset, the Top-Hit Index and the overview, read from the tree by `stat` alone, `publish_correction.post_steps_held`). `post_additions.assess` takes the correction as the producer of `complete` and the phase's other steps, and a declared addable step or overview as current when the correction holds it or its own record is current. Any other declared post step is planned through the post-addition route (ADR 0044), as for any published release. The Snakefile's shortcut refuses with a `WorkflowError` naming the step and the record, rather than answering "Nothing to be done", while one is uncovered (`post_additions.uncovered_post_steps`). A correction record without `post_steps` is refused by name, with what to do;
- an Increment's source record is derived from what the correction leaves (#647). `pixi run increment-source-record <id> --increment N …` follows the completion register record's `replaced_archive` back through each archived release for `complete.json` and each `completion-indexed-subset-<name>.json`, newest first. Where none is kept, as for OGS-00011, it takes the LD panel's path, ancestry and digest from the published Store's Completion provenance, bound to the correction by the candidate fingerprint `records/correction.json` recorded, and checks the Build's `--byte-genome` and `--dbsnp` against the nearest `completion-validate.json`. Each Indexed Variant Subset comes from `build.yaml`'s declaration, which the correction's post step ran from, checked against the published subset's `input_sha256`. Its `--overflow-only` value is the one fact no record and no Store keeps, and the record's `evidence` says it is `build.yaml`'s. The owner still attests the Variant Reference and dbSNP inputs (`--attested-by`, `--variant-reference-sha256`, `--dbsnp-input-sha256`, `--reference-evidence`). A Store no correction published still needs its own `records/complete.json`.

The old release is archived under `replaced/<UTC>/` as any republication's is.

### Preparing OGS-00011's splice (#647)

The splice adds the splice list's studies to OGS-00011, replaces the repaired ones under their own ids, and drops the owner's reviewed exclusions of published rows, in one Increment. Its preparation is one sequence, typed as below in a fresh checkout of the registry at the reviewed revision. Every root is named once and carried through every step: an Increment is published into a staged Artifact Root and a staged checkout (`publish-increment` refuses any other), so the sequence prepares those first, and the same roots serve generation, the source record, the check and the dry run.

**The checkout must describe the Store.** After a `publish-correction` (OGS-00011's effect-scale rescale, say), the Store at `$A` is the corrected release and the corrected bundle is in the checkout the correction ran from. Check out the revision that committed it, never one from before it. Step 4 is the first command that reads both: `generate-candidate --increment --artifact-root "$A"` reads the Store's own `manifest.json` and refuses, before it resolves anything, when its `release_id` is not the one the bundle's Validation Record names, naming both. A stale checkout is refused there, not at the source record.

```sh
# 0. The roots. $R is the fresh checkout; every command runs in it, through Pixi.
git clone https://github.com/opengwas/opengwasdb-stores.git "$R" && cd "$R" && git checkout <reviewed revision>
pixi install -e default && pixi install -e dev
export OPENGWASDB_SERVING_ARTIFACT_ROOT=/data/opengwasdb/stores-0.4.0     # serving: read only
export OPENGWASDB_SERVING_REGISTRY_ROOT=<serving checkout>/stores
A=<staged Artifact Root>  W=<Work Root>  RES=/data/opengwasdb/work/resolution  C=<new GWAS Catalog connectors dir>  T=<the tables folder>
P=/data/opengwasdb/raw/ebi-gwas-catalog  G=resources/generators/gwas-catalog-eur-hybrid
E=$G/release-eur-hybrid-full.yaml  K=resources/generators/opengwas-legacy-eur-hybrid/release-legacy-eur-hybrid.yaml
ROOTS="--registry-root $R/stores --resolution-root $RES"
# The staged parent: a reflink copy of the serving Store directory, records and work/ included.
mkdir -p "$A" "$C" "$T" && cp -a --reflink=always "$OPENGWASDB_SERVING_ARTIFACT_ROOT/OGS-00011" "$A/"
# 1. The legacy collection: inputs, connectors and inventory; then its reviewed tables.
pixi run opengwas-legacy refresh
pixi run opengwas-legacy place-reviewed --from <reviewed-rows folder>
L=$(ls resources/generators/opengwas-legacy-eur-hybrid/inputs/*/splice-list.tsv)
# 1b. The replacements' ids: every listed study and every decided rebuild placed and checked.
pixi run opengwas-legacy splice-tables --out "$T" --config $E
# 2. The GWAS Catalog Acquisition Manifest: every study in the splice at the file the list names,
#    each followed to its kept download; each replacement at the copy its current decision gives.
pixi run -e default python3 -m manifest_generation.providers.gwas_catalog.write_acquisition_manifest \
    --pass base=$P/eur-hybrid-download-manifest.tsv \
    --pass retry_transient=$P/eur-hybrid-download-retry-transient-manifest.tsv \
    --pass rescue_upstream_harmonised=$P/eur-hybrid-rescue-upstream-harmonised-manifest.tsv \
    --pass refresh_2026_11_19=$P/eur-hybrid-download-refresh-2026-11-19-manifest.tsv \
    --pass reacquire_changed_upstream=$P/eur-hybrid-download-reacquire-2026-11-20-manifest.tsv \
    --pass repool_557_2026_12_04=$P/eur-hybrid-download-repool-557-2026-12-04-manifest.tsv \
    --retire $G/acquisition-retirements.tsv --splice-list "$L" \
    --repairs /data/opengwasdb/raw/gwas-ssf/repaired --replacements "$T/replaced-ids.tsv" \
    --effect-scale-decisions $G/effect-scale-decisions.tsv \
    --workers 96 --hash-cache "$C/sha256-cache.tsv" --out "$C/gwas-catalog-ssf-eur-hybrid.acquisition-manifest.tsv"
# 3. The source metadata table beside it; name $C in $E's source_collection.connectors under a
#    new inventory snapshot_id, and freeze it.
cp $P/connectors/2026-12-04/gwas-catalog-ssf.source-metadata.tsv "$C/"
pixi run generate-candidate OGS-00011 --config $E --stage freeze --work-root "$W" $ROOTS
# 3b. The Increment's tables, from the list, the decisions, the bundle and that manifest.
pixi run opengwas-legacy splice-tables --out "$T" --config $E --acquisition-manifest "$C/gwas-catalog-ssf-eur-hybrid.acquisition-manifest.tsv"
# 4. Generate and emit the Increment: the roster's additions and replacements, and a drop of
#    every published row release_policy.reviewed_exclusions names, each a defect, so the
#    erratum is required. --drops <table> narrows the drops; an excluded published row it
#    leaves is reported in $W/OGS-00011/increment/excluded-not-dropped.tsv. The erratum's
#    text is read from a file: `pixi run` re-quotes its arguments and refuses an apostrophe.
#    Leave out --readmissions when $T/readmissions.tsv lists none, and --collection-config $K
#    when the roster takes no legacy study: an empty table, or a collection with no row, is refused.
#    --reason has no file form, so keep apostrophes out of it.
gen() { pixi run generate-candidate OGS-00011 --config $E --collection-config $K --cores 64 \
    --work-root "$W" $ROOTS --artifact-root "$A" --increment --selection "$T/roster.tsv" \
    --replacements "$T/replacements.tsv" --readmissions "$T/readmissions.tsv" --reason "<why>" \
    --erratum-issue <issue url> --erratum-text-file <erratum.txt> "$@"; }
gen --stage resolve      # resolves every study; the slow step
gen --stage verify       # checks the resolver's accounting against the receipt; render runs it too
gen --stage render       # renders the rows from the receipt, without resolving: resolve first
gen                      # every stage to emit, the resolution reused
# 5. The source record, derived from what OGS-00011's corrections left; then the check.
pixi run increment-source-record OGS-00011 --increment N --attested-by "<owner>" \
    --variant-reference-sha256 <hex> --reference-evidence "<locator>" \
    --dbsnp-input-sha256 dbsnp/<file>=<hex> [--dbsnp-input-sha256 ...] \
    --artifact-root "$A" --registry-root "$R/stores"
pixi run bundle-check $ROOTS
# 6. After the owner sets status: accepted with the acceptance block, and approves the run:
pixi run publish-increment OGS-00011 --increment N --dry-run --artifact-root "$A" $ROOTS
```

Step 2 hashes each distinct file the splice list's chains name once, in parallel, and holds each to its records (`manifest_generation.file_lineage`, the rule the legacy collection's writer also follows), with the cache `--hash-cache` names, keyed by path, size, mtime, device, inode and ctime, so a different file restored at the same path is hashed again; an entry an older cache wrote is read again. The effect-scale decisions, not the records on disk, choose every repaired copy:

- a replacement the decisions give no repair is read from its original download. GCST90002232 and GCST90002244 are replaced at a 1% MAF floor with their own beta and SE (the owner's decision on #643), so the withdrawn `se_from_p` copies the shared `repaired/` directory still holds for them are left, and named in the sidecar's `unused_repairs`;
- a replacement the decisions give a repair must have that repair's record, of that repair, or the writer refuses;
- a listed study whose repair the owner decided after the list was drawn is read from the decided repair of exactly the listed file, named in `decided_repairs_followed`: the 304d6c96fe6f list predates GCST90014054, GCST90044700 and GCST90096893's `reverse_effects` (#640), which the ddff2dde47fa list names. A listed copy of another repair, or of a repair no longer decided, refuses.

Steps 1b and 3b derive the Increment's tables (`opengwas-legacy splice-tables`), with `$T` a private folder. A listed study the bundle lacks is an addition. A listed study it holds excluded as `no_build_eligible_rows` is a re-admission: `changed` and `evidence` come from its frequency and repair records, its effect-scale decision and ADR 0046 §8's ruling. Where `release.yaml` names it, `never_admitted` quotes those sentences, and every committed revision of `analyses.tsv` must exclude it. An admitted Analysis whose decision says `rebuild` is a replacement: its `fault` is the decision's reason, its `issue` the first issue the decision's source cites, and a reviewed floor above the published one moves. Nothing is written unless every study is placed; the refusal names every one at once. `repaired` is read from the records: the checksum from the manifest, and the counts and stored scale from the decision. `original_sd` and the other scale columns are the resolver's, known only once resolved, so emit can refuse replacements whose `repaired` lacks them, all in one message. Then run step 4's `--stage resolve`, `--stage verify` and `--stage render` (render reads the receipt the resolve stage writes and verifies it again; it does not resolve). Run step 3b again with `--resolved "$W/OGS-00011/increment/bundle/analyses.tsv"`, which reads `repaired` off the resolved rows, and run step 4 again: resolution is reused. On 28 December 2026 the tables held 385 additions, 585 re-admissions (7 `never_admitted`) and 101 replacements, and `--stage prepare` passed for all 1,071 studies on private roots.

`--replacements` limits `--repairs` to the replaced studies, so the shared directory, which holds other collections' records too, can be named whole. On the ddff2dde47fa list and the rehearsal's six replacements it took 20 s cold and 0.8 s from the cache, at 0.34 GB with 96 workers. All 585 listed studies got a row at the listed file, 97 of them repaired copies, and GCST90002232's withdrawn copy was left unused. `eaf_source` and the MAF floor are not written by it: generation reads them from the `<id>.frequency.json` beside the file read, so a wholly filled file is `reference_panel` at 1%, a gap-filled one `reference_panel` at the ordinary floor, and a file filled from its own column keeps a blank `eaf_source`.

The drops are held to the owner's reviewed exclusions as they are now. Step 4 records every release config it consulted, `sidecars/reviewed_exclusion_configs.tsv`, whether or not one gave an exclusion it met, and each exclusion of an admitted study it met, `sidecars/reviewed_exclusions.tsv`. `emit`, `bundle-check` and step 6's gate load every recorded config again: a withdrawn or changed exclusion, or a new one of a published study the Increment neither drops nor reports, refuses until the Increment is rendered again. Staging then takes hours, so the gate hands the publisher each config and exclusions table it judged, by sha256 (`--hold`). Under the publication lock, before the marker, the publisher reads them again; a change refuses, names the file, and keeps the staged Increment, so running the same command again costs no build, and its gate says what changed.

The staged parent keeps the serving records as written: the steps the dry run reads take the parent from `$A`, and nothing in it is rewritten. A private run needs only private values for `A`, `W`, `RES` (a reflink copy of the kept Resolution Areas), `C` and `refresh --from`/`--connectors`. A run narrowed to a few studies takes the full tables, filtered to its studies. Give 3b `--only` with the run's roster: it places every study from the full inputs and keeps only the run's. `splice-tables` reads each replacement's checksum change from an Acquisition Manifest that names every replacement's decided copy. A manifest written for a few studies shows no change, and the refusal it then gives, that `repaired` is known only once resolved, is not cured by rendering. With `--resolved`, only the run's replacements need resolved rows. One with legacy inputs narrowed to a few studies also narrows `$K`'s `release_policy.ancestry_admissions` table to the rows of its studies: a row naming a study the run does not hold is refused, and removing the table would withdraw a reviewed admission (ieu-a-780's mixed-ancestry exception) the run needs. Run so from a fresh checkout on 28 Dec 2026, with five studies (two legacy, a readmission, GCST005327 and GCST90002232), the sequence emitted the Increment with the 81 drops, wrote its source record, passed `bundle-check` and printed the dry run's plan, in 4 minutes. GCST90002232 was read from its original download at a 1% floor.

### A Dense Store's Increment (opengwas/opengwasdb#508)

`pixi run publish-increment` takes an Increment for a Reference-Completed Dense Store of format 0.4.0 by the same commands (ADR 0045, 29 December amendment). What differs:

- **The axis is the Store's own** and never changes. A source row whose variant has no row there is dropped. The publication records how many each added Analysis lost (`increment_rows`), and prints the sum.
- **The source record** needs no Variant Reference digest. The dbSNP digests are the ones the Store's build read:

  ```bash
  pixi run increment-source-record OGS-00009 --increment N --attested-by "<owner>" \
      --reference-evidence "<locator>" --dbsnp-input-sha256 dbsnp/<file>=<hex> [--dbsnp-input-sha256 ...] \
      --artifact-root "$A" --registry-root "$R/stores"
  ```

- **A drop or a replacement** needs the Admission Record of every build that made the release: `<id>/store.opengwasdb.admission` and each published Increment's `<id>/work/increments/<nnnn>/admission`. Keep both, and copy both into a staged Artifact Root. The plan passes them oldest first, and names any that is missing.
- **Every ancestry the published Clumps record needs its Y and MT Stores declared** in `build.yaml` (`post.ld_stores_y`, `post.ld_stores_mt`). A Genotype Store given only as `post.ld_stores` clumped all three, and the splice refuses to guess that. OGS-00013, 14 and 15 declare none for AFR, AMR and EAS (29 December 2026). An Increment that only adds is not refused for this until its splice is planned, after the build and completion.
- **An interrupted build starts again.** `build-dense-vcf` keeps no checkpoint. An interrupted completion resumes, with `complete-dense-resume`.

### What is refused before staging (#647)

The dry run, and every run again before its first step, refuses what the splice and the completion would refuse that the published Store, the bundle and the plan already show. For an Increment with drops or replacements, it runs the engine's own `splice-release --plan` with the splice's argv but `--add`, to a destination that does not exist. The engine plans the drops from the published Store and writes nothing. That plan checks the source and its formats, every drop, the ancestry fallback and the Clumps declaration. It also checks each declared LD Store: every ancestry the published Clumps record must be named in each map, and each Store's identity on disk must match the recorded one. The reference pair and the Indexed Subsets are checked too. For a CPRA Increment, the completion's `--ancestry`, any `--min-cor`, `--thresh` and `--max-components` it passes, and its LD panel's digest (`opengwasdb ld-panel-digest`, about 3.5 minutes on OGL-00007) are held to the parent's recorded completion. What needs the built Increment cannot be known until the build and completion exist: the add side, the Increment's formats and pins, the union axes, and the dbSNP digests against its source record. What needs the written splice cannot be known before the splice writes. An Increment that only adds has no drop plan to run. On 28 December 2026 the live OGS-00011, with the 81 reviewed drops, passed under the current `build.yaml` and was refused under the one that named Y and MT LD Stores for EUR alone.

### An interrupted Increment stage (#647)

Run the same `pixi run publish-increment` command again. Before an Increment's build or completion starts, it writes a start record: its plan, its engine and the accepted content, in `work/increments/<nnnn>/<build|complete>.started.json`. A Store's completion does the same. The next run holds each step's leftovers to that record:

- **A successful record, with its outputs:** the step is not run again.
- **A checkpoint beside its destination:** the step is resumed with the engine's own command (`build-hybrid … --resume`, `complete-hybrid-resume <checkpoint>`). The engine refuses any parameter or input that changed since it wrote the checkpoint.
- **A committed destination with no successful record:** the engine finished and the run was stopped before writing the record. The step is recorded from the start record, and a checkpoint the engine had not yet removed is set aside.
- **A missing, unreadable or mismatched start record:** the run refuses, names why, and moves nothing. Mismatched means another plan, engine or accepted content.

**The build's worker count.** `--build-workers N` runs the Increment's build (`build-hybrid`, or `build-dense-vcf` for a Dense Store) at `--n-workers N` for this run, in place of the published build's (OGS-00011's `build.yaml` sets 10, chosen for all 3,317 studies). Only that value may differ: every other argument is held to the published build's as before, and neither the accepted Increment nor `build.yaml` changes. The Step Record keeps the count used. A resumed run may give another count, or none, because the engine leaves `n_workers` out of a resumed build's parameter comparison. The dry run prints the build at the count given. Publication compares each recorded build with its plan except for that one value (`increment_plan.same_but_build_workers`); a count beside any other step is a difference.

A leftover `.<destination>.tmp.*` staging directory and a lock file no process holds don't stop the run. The staging directory is left in place for the operator to delete.

The splice keeps no checkpoint, and writes a start record too (`splice.started.json`). The table lists every moment a run of `publish-increment` can die, from the first file it writes to the removal of the publication marker, what each leaves, and what the same command does next. "Afresh" means it refuses, moving nothing, and names `--start-afresh`.

| Killed | Left on disk | The same command next |
|---|---|---|
| Holding the Increment lock, before any file | the lock file | starts; no process holds the lock |
| Between the two derived manifest files | `work/increments/<nnnn>/analyses.tsv` alone | afresh: "only one of them was written"; `--start-afresh` moves both aside |
| After the pair, before the build's start record | the pair | reuses the pair (it is current) and builds |
| After the build's start record, before its first checkpoint | the start record, perhaps `.observed.opengwasdb.tmp.*` | builds |
| Building, with a checkpoint | the checkpoint, the engine's staging directory | `build-hybrid … --resume`; a build killed outright is refused by the engine ("holds no staged release"): afresh |
| After the build committed, before its record | `observed.opengwasdb`, perhaps its checkpoint | records the build from its start record; sets the checkpoint aside |
| After the build's record | the recorded build | reuses it |
| The same five moments of the completion | the same, for `completed.opengwasdb` | the same, resuming with `complete-hybrid-resume <checkpoint>` |
| In the Observed-View Check, before its record | perhaps its verdict | sets the verdict aside and checks again |
| In the splice's plan (`splice-release --plan`) | its record, perhaps | plans again; the plan writes nothing |
| After the splice's start record, before it commits | the start record, the engine's staging | splices again |
| After the splice committed `.partial`, before its record | `store.opengwasdb.partial` | sets it aside before planning (the engine's plan refuses an existing `.partial`), then plans and splices again, the build and completion reused |
| After the splice's record, before the stage receipt | `.partial`, its record and its plan's | reuses the splice and its plan record, each held to this plan and engine (a damaged plan record: afresh), checks it again and writes `stage.json` |
| After the stage receipt | `stage.json`, `.partial` | publishes the finished stage |
| Preparing publication, after the prepared `work/` (`increment-work-prepared`) or the folded bundle (`publication-started`) | `.<id>.increment-<nnnn>.publication`, perhaps the staged bundle | publishes from the prepared payload once it verifies; refuses a changed one, the Store untouched |
| After the marker, at any of the swap's boundaries (`store-set-aside` … `register-record-written`) | the marker and a swap partly done | recovers: each step checks what is done and finishes it, then removes the private Increment Stores |
| After the marker's removal, before the private Stores' removal | `increments/<nnnn>/observed.opengwasdb`, `completed.opengwasdb` | reports the Increment published and removes them |
| In `--start-afresh` | some leftovers set aside | `--start-afresh` again sets aside the rest |

`tests/increments/test_increment_execution.py` kills the stage between the manifest files; as each step starts; in the build at its checkpoint, with its release staged, after its commit and after it finished; in the completion with its release staged; and after the splice's commit and its record. `test_increment_publication.py` kills the publication at each of `INCREMENT_PUBLICATION_BOUNDARIES`.

A build killed outright (SIGKILL, the OOM killer, a lost host) leaves its staged release in that staging directory, outside the checkpoint. opengwasdb then refuses to resume it ("holds no staged release to resume"). To start afresh, run:

```bash
pixi run publish-increment OGS-00011 --increment N --start-afresh \
    --artifact-root <staged artifacts> --registry-root <staged checkout>/stores
```

It moves aside the Increment's private Stores, checkpoints, staging directories, derived manifest pair, Admission Record, Observed-View verdict, the staged copy its splice's start record names, start records and step records. Each is kept as `<name>.set-aside-<UTC>`, and the command then builds again. Nothing is deleted. It refuses once the stage has finished or a publication is pending. `--dry-run` prints which steps would resume or be reused.

Recovery is manual and confined to the Store (ADR 0045's amendment). The catalogue is never rewound, and a pinned old `release_id` resolves to the archive or refuses.

- **Before the marker**, a killed run leaves the old Store serving, with the snapshot and the `.partial` beside it. The next run refuses and names the resolution: `pixi run release OGS-00011 --resolve-snapshot restore`, then move `.partial` back to the staged name.
- **After the marker**, only `pixi run release OGS-00011 --recover-publication` finishes the publication. Before either Store moves, it checks that both `work/` files can be replayed: each is the old file with its staged replacement intact, or the new file. A live file that is neither, or a staged replacement a crash lost, is refused with nothing moved (#619 review 2). The staged files, their directory and its parent are fsynced before the marker is written. Recovery re-reads the content digest before it moves anything, then puts the `work/` files in place and gives the Store's files their write bit back.

Nothing is written into the catalogue by this route; `pixi run catalog` rebuilds it after publication. Until it does, the published Store is newer than the catalogue's description of it. The publication plan names that window and bounds it. The catalogue's promotion lock and forward-only rule (`docs/spec/analysis-catalog.md`) keep a concurrent release's version from being dropped.

**Publishing an accepted effect-scale correction** (#643, [ADR 0046](../adr/0046-shared-hybrids-take-analyses-from-several-source-collections.md) §10, opengwasdb ADR 0122). The third same-ID outcome, `effect_scale_corrected`, fixes Analyses whose declared effect scale was wrong: their stored SE is multiplied by one factor each, and their scale columns are corrected. It is never an Increment's declaration (`correction.REFUSED_OUTCOMES`) and never shares a release with another change. The reviewed table, `analysis_id basis stored_effect_scale n_cases n_controls source reason`, then `source_unit` where a row is `divide_sd`, then `stored_n_evidence` where a row is `correct_sd`, and after it, optionally, `n`, the one N a `correct_sd` row typed, is kept in the Release Bundle (by convention under `corrections/`). `opengwasdb rescale-effects <store> <bundle>/corrections/<name>.tsv --into <store>.rescaled` writes the corrected release beside the live one, with a fresh `release_id`: the table is the second positional argument, and the engine has no `--table` option. `--plan` in place of `--into` prints every factor and writes nothing; on the live OGS-00011 it planned all 224 Analyses of `effect-scale-review/rescale-ogs-00011.tsv` in 1.5 s. The owner accepts it, and the same command as above publishes it:

```text
pixi run publish-correction OGS-00011 \
    --staged /data/opengwasdb/stores-0.4.0/OGS-00011/store.opengwasdb.rescaled \
    --acceptance <reviewed>/rescale-acceptance.yaml
```

The acceptance record (`ogstores-effect-rescale-acceptance-v1`) names the owner's approval, the reason, the registered release, the live parent and the candidate by `release_id` and fingerprint, the table by its path inside the bundle and its sha256, and the erratum text. Two keys have no default and an acceptance without them is refused:

- `read_back`: the regions the read-back asks, each `CHROM:START-END`, at least one. The owner picks them for the Store, so that they hold variants of every rescaled Analysis and reach every stored copy of the SE (below). Together they span at most 64 bands of 25 kb: each band is an engine query of each release, about 2 s of start-up apiece on OGS-00011, so wider regions are refused rather than left to run for hours.
- `unsettled`: the Analyses the review could not settle, left as they are. Each must be named in the erratum text. An empty list says there are none; it is never assumed.

The factor is never typed: it is read from the engine's record, `provenance.effect_rescale`, on the candidate's root manifest. The review reads no plane:

- **Identity.** Each release is read once through `opengwasdb info --fingerprint --analysis-map`, side by side, without `--content-digest`. Both must be the accepted releases, of the same Store and format, and both Reference-Completed (`completion_state`, as the Stores report it): an Observed-Only release is a build phase's, which a correction does not replace. The candidate's `release_id` is new and its Analysis map is the parent's.
- **The file inventory.** Both releases are listed by `lstat` alone (`correction_review.inventory`), and may differ only in the files `rescale-effects` writes (`correction_review.rescale_writes`): each manifest and `analyses.tsv`, the overview, each Indexed Variant Subset's `zarr.json`, and the chunks of every `se`, `se_*` and `beta` array. Every other file keeps its size and modification time, as the engine's copy leaves it. A file the live Store holds and the candidate lacks (an Indexed Variant Subset added to the live Store after the copy, say) refuses, since publishing would lose it; so does any other changed or added file, named. On OGS-00011 the listing takes under a second per release.
- **One standalone step.** The candidate's lineage is the parent's with exactly one `opengwasdb rescale-effects` entry after it. That entry was made from the live parent, by `release_id` and fingerprint, adds and drops nothing, names no Increment, and keeps the count. Every other provenance key is the parent's. A rescale made after another unaccepted change, or beside an Increment, is refused.
- **The engine's record against the table.** The parent's record lines, if any, come first and unchanged; the rest are this run's. They must name exactly the table's ids, each once, in the engine's shape, with the table's basis, target scale, counts (a blank count is the one the release held), source and reason. A `label_only` line has factor 1. A missing record, an extra Analysis or an absent one refuses. A line takes one of the engine's shapes and no other (opengwasdb v0.47.0, ADR 0122 decisions 8–15, and `correct_sd` below): a bare line; a `linear_0_1` line whose guard read the Analysis's cells, adding `implied_sd`; and a `divide_sd` line, adding `implied_sd` and `source_unit`. `implied_sd` is `{sd, dispersion, cells}`, with `sd` finite and positive, `dispersion` finite and not negative, and `cells` a whole number of at least 100. A `source_unit` is the table's, and one that says the trait was standardised (SD, standard deviation, z-score, rank, normalised, inverse normal) refuses. A `divide_sd` Analysis's corrected columns must read as SD units per the SD its own SEs imply, of a trait in that unit: `stored_effect_scale` `sd`, `original_sd_method` `estimated_from_source_maf` (never `source_provided`, a trait's own SD), `original_effect_scale` its `source_unit`, `original_sd` the implied SD to six significant figures, and a factor of exactly one over it. These are the cells the bundle and the Catalog then carry. A fourth shape comes with the engine's `correct_sd` (opengwasdb ADR 0122 decisions 21–27; read here before the pin reaches it, #647): its `implied_sd` adds `n` (`{min, median, max}`, whole least and most, a median between) and `maf_min` (above 0, at most 0.5), and the line adds `implied_sd_at_sample_size` (`{sd, dispersion, cells}`), `implied_sd_all_frequencies` (the same with `n`, at least as many cells as `implied_sd`), its `stored_n_evidence`, and, where the table typed one, `n` as typed, a whole number to which both measurements' `n` are held. The evidence and the typed `n` must be the accepted table's, like every other column. Where the Analysis's frequencies are the completion panel's (its SD `estimated_from_reference_maf`; opengwasdb ADR 0122 decision 28), the line adds `frequency_panel` (`ld_panel_id`, `ancestry`), which must be the panel the release records it was completed on (`provenance.completion`) and which the evidence must name, and `implied_sd_by_frequency`: `implied_sd` in the minor allele frequency bands 0.1–0.2, 0.2–0.3, 0.3–0.4 and 0.4–0.5, each with the N it used, together exactly `implied_sd`'s cells and each within `within` (0.02) of its SD; that SD's tier stays `estimated_from_reference_maf`. Its columns must be a build's that estimated the SD at each variant's own N: only `original_sd` and `original_sd_dispersion` move, from an `sd` Analysis whose SD was `estimated_from_source_maf`, `original_sd` becoming the old one times the implied SD to six significant figures, the factor exactly the old over the new, and the dispersion the old SD times the measured one. The engine's `undo_estimate` (opengwasdb ADR 0122 decisions 29–34, #643) undoes an SD a build estimated for a study already per SD: its factor is exactly the `original_sd` it undoes, whose method must be an estimate's (never `source_provided`) and which the table's `sd_to_undo` must equal; its `implied_sd` holds `n` and `maf_min` as a `correct_sd` line's does; it states the source's words (`source_unit`) or an argument from its numbers (`numeric_argument`), one of them, and `beyond_tolerance` where its table did; and its columns become those of a source per SD: `sd`, `declared_standardised`, and no `original_sd` or dispersion. The engine's `known_sd` (opengwasdb ADR 0122 decisions 35–38, #643) puts an `sd` Analysis per an SD of its trait that is known rather than measured, which is the one for an interaction, whose cells are no evidence of it: the table states `trait_sd`, a plain positive decimal, `1` for a trait its study standardised, and `trait_sd_evidence`, which must hold that number. Its factor is the `original_sd` a build divided by, or 1 where it holds none, over `trait_sd`; its columns become those of a source that gave its SD (`source_provided`, `original_sd` the `trait_sd`), or, for `1`, of a source per SD; it holds no `implied_sd`, and it refuses an Analysis whose SD its source gave already. Any line may also correct the recorded `sample_size`, and with it `completion_reference_n`, stating its `sample_size_evidence`; a `sample_size_only` line does only that, with factor 1. A line may also say what its effects are (ADR 0047, opengwasdb ADR 0128): one that sets any of `effect_unit`, `effect_type`, `effect_exposure`, `effect_exposure_unit` and `effect_derivation` holds all five in its `from` and `to`, each the table's or, where the table is blank, the one the release held. A `labels_only` line does only that: its factor is 1 and no scale column but `sample_size_kind` moves. A `sample_size_only` line sets no label, and a line that gives `source_units` always names its `effect_unit`. A log odds or log hazard row whose case counts are not known says `unknown` in both count cells, and its line records them blank. The registry does not judge which words a label may hold: the engine holds each row it writes, and `validate` the release, to a build's rules. An Analysis rescaled before is rescaled again only by a line whose `follows` is the `at` of the last one, and every line starts from what the one before it wrote. The table's optional columns may come in any order, each once. The erratum of a correction holding a `divide_sd` line must say its new scale is "per SD, estimated from the study's SEs", and must not call that SD the trait's own (`correction_review.divided_erratum_errors`); the record keeps each line's `implied_sd` and `source_unit` with its factor.
- **The rows.** Both releases' `analyses.tsv` are read once. The candidate's header is the parent's with any scale column it lacked appended, in the engine's order, and after them any of the five effect label columns it lacked, where a line sets a label. A rescaled row's scale columns are its line's `to`, after a `from` that is the parent's, and so are its `sample_size` and `completion_reference_n` where its line records a sample size and its effect labels where its line sets one. Every other cell, and every cell of every other Analysis, is the parent's.
- **A read-back** (owner, 12 Dec 2026: "after a targeted repair, check the file inventory, the rules that read what was written, and an ogquery read-back"). Both releases are asked the same questions through the engine's queries, with `--format json`, at most four at a time (`correction_review.read_back`). Each answer is compared whole, as arrays: the same associations must come back, a rescaled Analysis's Z and EAF are its parent's and its SE and beta its parent's times the factor, to 2⁻¹⁰ relative (beside a residual SE plane, 5e-7 and a `float32` rounding of each side's SE and beta, 7.4e-7: `correction_review.read_back_rtol`), and every cell of every other Analysis is its parent's. Each stored copy of the SE the candidate holds, as its inventory shows, is read:
  - the Dense plane and the Overflow, by `query-range-phewas` over each band (at most 25 kb) of the `read_back` regions. A Hybrid's Dense Component, `<store>/dense`, asked the same, tells the plane's cells from the Overflow's;
  - each 5e-8 Top-Hit tier (a Hybrid has two: its Overflow's at the root and its Dense Component's), for every rescaled Analysis. `query-top-hits` cannot be asked for one Analysis: it answers every Analysis's hits in map order, and OGS-00011's 5e-8 tiers hold 31 million rows. So the registry slices the tier's own arrays read-only by its `analysis_offsets`, one or two chunks per Analysis, and compares Z, SE and EAF with its predecessor's (a tier stores no beta). Comparing each copy only with its own predecessor would let the tier and the plane drift apart, so up to six of each tier's rescaled rows are also held, in the candidate, to the association each copies, found by a one-base `query-range-phewas`: SE, and the tier's Z times SE against the association's beta, to the engine's own `top_hits.se` tolerance of 1e-6 relative. The record counts them (`tier_rows_copying_their_association`);
  - each Indexed Variant Subset, by `query-analysis --indexed-subset` for the first rescaled Analysis the Dense Component holds. That command takes no region, so its answer is read as a stream (`store_info.stream_engine`) and both releases are compared in step, at most 250,000 associations at a time (`READ_BACK_BATCH_ROWS`), the bound the 25 kb bands give the regional queries.

  The registry reads a Store through the engine's commands (ADR 0023), and decoding their JSON in Python stays: the whole read-back took 75 s of the 10-minute budget on OGS-00011. A residual SE plane (`int8_residual`) is held tighter: its rescale moves each Analysis's intercept, within the engine's 5e-7 of its factor (`effect_rescale.INTERCEPT_RTOL`), and multiplies its exceptions instead of rounding its cells again, and every SE beside it is `float32`. 2⁻¹⁰ would pass two factors exchanged that differ by 0.086%, as OGS-00009's ukb-b-588 and ukb-b-1998 do. On a full scratch rescale of OGS-00009 (Dense, Reference-Completed, 2,243 of 2,514 Analyses, opengwasdb 0.47.0), the decoded SE of every cell in three 10 kb regions was within 3.5e-7 of its parent's times the factor (365,107 cells, observed and imputed). `rescale-effects --into` took 75 s (7.6 GB peak). `publish-correction`'s preparation accepted it in 68 s, 59 s of them the review, at 3.4 GB peak. Against its source, a cell on that plane is still only as close as the plane's own half step, about 0.2%. The full rescale was repeated after #643's first review round, through the same preparation, with the committed bundle unchanged (it predates the opt-out column, and nothing records an opt-out) and the read-back held to 7.4e-7: accepted, the review in 48 s and the whole preparation in 56 s at 3.4 GB peak, over 2,958,657 rescaled cells (the Dense plane, the Top-Hit tier and the `hm3` Indexed Variant Subset). `--into` took 284 s that time, at 7.6 GB, on a host under a load of about 30.

  Two changes were proposed in #643's first review round and not taken. The engine writes a residual plane's exception table as one shard, so `--into` reads and rewrites it whole: 75 s and 7.6 GB for OGS-00009's whole correction, already ruled on for the engine's lane (U1). And the read-back's comparison stays in the registry's threads rather than spread over workers: 59 s against its 10-minute budget, at 3.4 GB.

  A copy is required only where it holds data of a rescaled Analysis: a Hybrid's Dense plane for the Analyses its Dense Component maps, the Overflow where its per-Analysis `ragged/offsets` hold cells, a tier or subset where the parent's own rows are found. A required copy with no compared cell of a rescaled Analysis refuses, naming it, and the record names each copy that held none (`correction.read_back.held_none`): an Analysis stored only in the Dense plane, as two of OGS-00011's are, is rescaled alone; so does a rescaled Analysis with no compared cell anywhere, named, and no compared cell of an Analysis left as it was. The engine cannot run named `validate` rules on chosen parts of a release (`validate` has no rule selection), so the read-back stands for "the rules that read what was written".
- **The bundle.** Each rescaled active row's scale columns, and its `sample_size` where its line records one, as far as the bundle carries them, must be the parent's (they become the corrected ones) or already the corrected ones. Any other value refuses. The bundle's header never changes: the effect labels stay in the Store and in the Validation Record's `effect_scale_corrections`, and a rebuild is refused until the bundle carries each label a correction set (`amendment._unapplied`). `original_sd_dispersion`, which the engine writes and the bundle does not carry, is compared only where both hold it. As it stands, the bundle must describe the live release by id and row, as any correction's does above. The reviewed opt-outs of per-variant N the replaced Validation Record accepted unrecorded (`correction.unrecorded_exclusions`) are carried through this check and the second one below, each checked again against the release's own rows (`correction_review.carried_exclusions`). OGS-00011's GCST90854190, whose `n` column is a placeholder (owner ruling 24 Dec 2026), is one.
- `sd_estimation.tsv` is left as it is. It records how each Analysis's SD was estimated, and no reader takes an effect scale from it.

The engine has already proven what it wrote: every rescaled shard read back, every other file held to its size and time. So the route runs no `validate`, which reads every plane (about 30–40 minutes on OGS-00011). The replaced Validation Record's verdict and warnings stand. Its `correction.validation` says so; its `observed.validation_elapsed_s` is the review's.

Then, under the run lock, the shared publication path runs as above, with these differences:

- The bundle's own `analyses.tsv` is not written before the Store is swapped, so the bundle never describes a release that is not serving. The corrected rows are staged with the derived `work/` files, as `bundle-analyses.tsv` in `work/correction-<UTC>/`. A copy of the bundle with those rows, and with this correction in its Validation Record's history, is held to the candidate there, with the candidate's sample sizes and the carried opt-outs. The derived `work/` files are made from that copy, and the copy is then removed. The marker's `correction_work.bundle_analyses` binds the bundle file's sha256 before and after. Both are hashes of the file's bytes: the rows are rewritten keeping each line's own ending, so a CRLF bundle stays CRLF, and replay writes and archives bytes, never text.
- `register.complete_publication` writes the rows after the Store swap and the `work/` files, as one more staged file. The old file is kept in the archive as `bundle/analyses.tsv`. Recovery checks it can be replayed before either Store moves, like the `work/` files. A run stopped before the marker leaves the bundle as it was, and a snapshot restore ends with bundle and Store agreeing. A run stopped after the marker is finished by `--recover-publication`, which writes the rows.
- The `correction` step record's inputs are the acceptance and the table. The register record's only input is that record, and the replaced `validate` record is archived with the rest.
- The `correction` block adds `outcome: effect_scale_corrected`, the table, and each rescaled Analysis with its basis, factor and scale columns before and after (`rescaled`). It also records the read-back's regions and counts by copy, the bundle's `analyses.tsv` sha256 before and after, the carried `unrecorded_exclusions`, `unsettled`, and `after_increments`: how many Increments were published before it.
- Both live records carry the previous `increments` list forward unchanged. They also gain an entry in `effect_scale_corrections`: the release, the table by path and sha256, `rescaled`, the erratum and `unsettled`. Every later publication carries that list as it carries `increments`.
- The marker binds the candidate by `release_id` and fingerprint, with no content digest; the seal holds its bytes from the review to the rename.

After publication it is the completion phase's producer like any correction. `amendment.correction_current`, `published_store_changes`, `membership_changes` and `post_additions` read it as current. While `increments` still has `after_increments` entries, it is the latest publisher, and the `work/` files are held to its hashes. A published Increment's row of a rescaled Analysis is read with the corrected scale columns that `effect_scale_corrections` records, and with no other change, but only for corrections published after that Increment. Each correction is placed by the release it rescaled (`replaced_release_id`), which an Increment published (`published.release_id`), the first Increment was spliced onto, or an earlier correction published. So a replacement published after a correction keeps the row it declared, and a later correction applies over it (`increment.rescaled_since`, used by `_check_folded` and by `admitted_later` for a withdrawn add's retry). A correction that cannot be placed while Increments are published is refused. A later splice, a catalogue rebuild or an amendment starts from it.

A forced rebuild of a release whose bundle holds an accepted effect-scale correction is refused, naming each correction (`amendment.refuse_changed_bundles`). The Build Recipe and the sources do not yet apply the reviewed table, so a rebuild would store linear effects labelled as log odds. The refusal stays until the generator applies the table.

**Adding missing post steps to a published Store** (#528, [ADR 0044](../adr/0044-missing-post-steps-are-added-to-a-published-store-in-place.md)). A recipe that gains `post.rho`, `post.clumps` (with `post.ld_stores`) or a standalone `post.top_hits` after its Store was published gains them with one command, with no `--config force=1` and no rebuild:

```sh
pixi run release-dry OGS-00015   # the plan: the missing steps, overview, validate, register
pixi run release OGS-00015
```

A Dense build and every completion build the Top-Hit Index inline and plan no `top-hits` step, so none is added there; a Ragged build phase's is.

Before Snakemake, and after recovery and the leftover-snapshot refusal, the entry point asks `post_additions.assess` about each release it is named, unforced (`all` names none). A step's evidence is *current* when its record succeeded and, for an addable step (`top-hits`, `rho`, `clump`) or `validate`, planned it as the recipe plans it now, at the root it was written under: a `clump` record from another LD Store mapping is not current. A release is the mode's when its last phase has published (`records/register.json`, or `records/completion-register.json`) and its Store path exists, and that phase lacks current evidence for an addable step or `overview` (or, once the mode has published it, for those or `validate`), and for nothing else. A release that completes its own Store and has not yet published its completion phase is not: completion comes first, and the post steps run in its completion phase. The plan is the lacking addable steps in plan order, the declared `overview` (`completion-overview`) when anything is added or its record is missing, then `validate` and the register. A later step with current evidence (an Indexed Variant Subset) is not rerun. Snakemake is not run for a release the mode takes. Under that release's lock, `post_additions.add_post_steps`:

1. refuses, writing nothing:
   - a bundle that no longer plans the Store it published: `amendment.published_store_changes`, ADR 0037's baseline (Store-writing argv, with #341's and #428's exceptions, and membership), the one walk `bundle_changes` uses too;
   - a leftover `publication.json`, `.partial`, `.backup`, completion checkpoint, `work/complete.started.json` or records snapshot, naming the remedy;
   - a release directory, Store, `.partial` or `.backup` that is a symlink (`run`'s no-follow guard), before anything is copied;
   - a published Store whose `opengwasdb info` format is not `REQUIRED_FORMAT_VERSION` (0.3.0), before staging;
   - a `validation.yaml` that `register` did not write;
   - a runtime `runtime.verify_runtime_for_releases` refuses for the steps to run;
   - a filesystem on which a probe file beside the Store cannot be copied by `cp --reflink=always`, naming it (`stat -f -c %T`). There is no fallback to a full copy;
2. through `staged_publication.publish`: copies `records/` to a forced run's snapshot, removes the records of the steps it reruns (they are in the snapshot), and stages the published Store at `store.opengwasdb.partial` with `cp -a --reflink=always`;
3. runs the planned steps, then the phase's `validate` (with its `--ld-store` pairs), through `run.execute_step`. A step that does not succeed is refused, a failed `validate` naming its errors, and each record is held to its planned argv (`register.check_argv_drift`). A Store `publish_rewrite` published (a `rewrite` block in its register record) is held to ADR 0043's deviation rule (`publish_rewrite.judge_findings`): a warning refuses it unless it is a recorded deviation or one the publication carried (`rewrite.carried_warnings`, once per recorded copy) or accepted as legacy (`rewrite.legacy_warnings`);
4. writes `publication.json` with `replaced_store: archive` and the snapshot, through `staged_publication.republication`, and calls `complete_publication`: the old Store, its records and its Validation Record go under `replaced/<UTC>/`.

For a completed Hybrid (`layout: hybrid`, the published phase reference-completed) the plan begins with `recount-top-hits <Store>` (`completion-recount-top-hits` in a completion phase; ADR 0044's 26 Nov 2026 amendment, opengwasdb#509): it corrects `n_hits_5e8`, `n_hits_5e6` and `n_hits_5e4` in place and regenerates the overview, and runs before the addable steps. It accompanies additions and does not make a release this mode's; `plan()` never holds it, so the runtime guard does not probe for the command and a missing one fails the step. Its record is an input of the new register record like any step this run ran.

Any failure before the marker (a refusal, a failed step, a validation error, Ctrl-C, SIGTERM) removes the staged copy (unlinking, never following, a symlink), copies the failed step's record to `work/post-additions-refused-<UTC>-<step>.json`, and restores `records/` from the snapshot, whose path is known before it is copied; Ctrl-C and SIGTERM are ignored while it runs. The entry point exits 1 for a refusal. For an interruption it exits 130 and names the state left: rolled back before the marker, pending while the marker stands (the next `pixi run release <ID>` finishes it), or published once the marker is removed. The published Store and `validation.yaml` are untouched before the marker.

The Validation Record is the published one with what this run measured: `status`, `checks.store`, `warnings` and `errors` from this `validate` (plus `register`'s resolver-engine warning), `validator`, `observed.format_version`, `store_bytes` and `validate_status`, `has_rho` when `rho` was added, `has_clumps`, `n_loci_5e8` and `n_unclumped_5e8` when `clump` was, and `build_elapsed_s` with this run's step times in place of the rerun steps'. `build_environment` keeps the engine that wrote the Store; its `engines` drop the rerun steps and add this run's. `acceptance`, a rewrite's `rewrite` block and every other block are carried, and a `post_additions` list gains an entry: `added_at`, `steps` (the steps added or regenerated), `records` (every record this run wrote), `release_id` and `replaced_archive`. The phase's register record keeps the published `inputs` but those this run reran, then adds this run's records, and carries `rewrite` and `post_additions`.

The publication finishes through `release.finish_publication`, as every entry-point publication does: `complete_publication`, then Snakemake's metadata for every record the addition's register lists, in one `--cleanup-metadata` call (`release.publication_outputs`), then the marker, last. A step now follows an added one, so its recorded inputs changed and Snakemake's `input` rerun trigger would otherwise fire. Recovery runs the same function, so an interrupted cleanup keeps the marker and is replayed by the next run.

Every unforced release a run requests is assessed, `all`'s included. Once a release is the mode's (it lacks an addable step, or the mode published it: `post_additions` in its register record), a changed Store-writing argv or membership, or a register record that did not succeed, is refused, naming it, whatever Snakemake would schedule. `post_additions.current` holds when the mode published the release, every step of its phase has current evidence, and the bundle still plans its Store. For such a release the Snakefile makes `ancient` only the edges between post steps and into the register (`settled`), so `pixi run release all` and a direct `snakemake` do not reschedule a later step whose record is now older than the added record before it (an Indexed Variant Subset, a completed Store's Observed-View Check). A build's, a completion's or a manifest's inputs are never settled, so a newer build manifest still schedules the build, which an unforced run refuses. Nothing is settled under a run that forces the release (`--forceall`, `--forcetargets`, a rule, or a `--forcerun` path under it, as `--config force=1` passes), so a forced run schedules the whole chain. A named release the mode published with nothing missing is handed to Snakemake, which finds nothing to do. A release the mode never published is decided by mtimes, as before.

**Before the marker, a crash leaves the old release in place.** The Store and `validation.yaml` are untouched, and the leftover snapshot makes the next run of that release refuse to start, forced or not (decided in review on 7 Oct 2026). The refusal names the snapshot and the two resolutions, which an operator chooses and the entry point carries out:
- `pixi run release <ID> --resolve-snapshot restore` replaces `records/` with the snapshot, when the killed run had already rewritten records;
- `pixi run release <ID> --resolve-snapshot delete` deletes it, when `records/` is known to describe the Store beside it.

An interrupted corrected rebuild (a bundle declaring `release_revision`) is
not recovered automatically (#627; ADR 0045, amendment of 17 Dec 2026). Its
marker carries `identity.correction`, and neither the next run's recovery
nor a failed run's settlement finishes it: both leave the marker, the
staged Store and that release's records snapshot as they are, name the
remedy, and go on with other releases. A run of that release is refused
while the marker stands. After checking the staged Store, the operator
runs `pixi run release <ID> --recover-publication`, which takes that
release's lock and finishes that one publication only, verified as any
recovery is: the identity, fingerprint and digest of every byte the marker
bound. A Store that does not match is refused with its marker kept.
`--recover-publication` takes exactly one release id, and no `--dry-run`,
`--resolve-snapshot` or `force`. Nothing is rolled back and no other Store
or the catalogue is touched. A run that succeeded settles its own
correction's publication as before.

That rule has one owner: `register.complete_publication`, which every route
to a pending marker goes through, takes who is finishing it (`by`). A route
that meets a marker on its way (`BY_ROUTE`: the next run's recovery, a failed
run's settlement, `publish-increment` as it starts, `publish-rewrite`, an
Increment's publication, and the completion phase's first step) finishes an
ordinary marker as before and refuses a correction's with
`CorrectionPendingError`, naming the command, before anything changes. Only
`--recover-publication` (`BY_OPERATOR`) and the run or call that wrote the
marker (`BY_OWN_RUN`: `register_release`'s own commit, a staged
publication's, a succeeded run's settlement) finish one. The completion
phase's first step finishes its build phase's correction marker only under
the entry-point run that wrote it: Snakemake's `release_run` stamp is no
later than the marker's `written_at` (`register.written_by_run`); a marker
from an earlier run, or a direct `snakemake` run, is left for the operator.
Under `--stage`, a recovery also reads the serving deployment's history
again before it renames or records anything
(`release_identity.require_unclaimed(..., serving_only=True)`): an id that
serving has published since the marker was written stops it, with the
marker, the staged or renamed Store and the registry kept. The staged root's
own history is not read again, so the Store already renamed into place
there is not mistaken for a claim. Every staged recovery that is not the
publishing call's own does this, an Increment's replay included: it checks
the `release_id` its marker's Validation Record publishes, which
`increment_recovery.verify_recovery` has bound to the prepared payload, before
the bundle exchange or any Store moves. A serving archive without a readable
record (serving moves its predecessor aside before it writes one) refuses as
unknown history. One staged publication keeps an id serving has served: an
in-place addition (ADR 0044), such as a Rho Matrix added to a staged copy of
a serving Store, is the release it adds to. It is let through, initially and
on recovery, only when its own marker says so throughout
(`register.same_id_addition`): the Validation Record's last
`post_additions` entry was written with the marker and names the id, the
record it replaces published that id, the marker's verified identity is that
id, and it is no correction. The staged Store must still match that identity
(`verify_staged`), so changed content is refused, and a marker without that
evidence meets the collision check.

Either resolution also clears Snakemake's marks that the killed run's outputs (the release's records and derived manifest) are incomplete. Otherwise a restored record would stop every later run with `IncompleteFilesException`. A whole-host crash also leaves Snakemake's lock on the working directory. If a later run reports it, check that no other run is active, then run `snakemake --snakefile workflow/Snakefile --unlock`. That writes nothing under a release.

**Nothing deletes an archive.** `publish_store(force=True)` renames the old Store into it rather than removing it, and so does crash recovery of a `store.opengwasdb.backup` found without a marker. An archive failure is raised, never swallowed. **A forced run's archive holds a full Store**, so replacing a release costs its size again in disk until a person deletes the archive: 2.7 GB for OGS-00005 and about 35 GB for OGS-00009; OGS-00010's was 50 GB before #312 retired it. Only a completion phase deletes a Store, the one it replaced, and only under its marker.

Tests inject crashes at each named boundary through `run.fault_boundary` and the test-only `OGSTORES_TEST_KILL_AT` and `OGSTORES_TEST_KILL_GROUP_AT` variables. The boundaries are the register job's (`register.PUBLICATION_BOUNDARIES`) and the entry point's (`release.ENTRY_POINT_BOUNDARIES`). `tests/register/test_register.py` kills or fails the publication transaction at every register-job boundary and completes it: a forced replacement at each boundary it crosses, and a completion phase's, which deletes the old Store, at each it crosses (`old-store-deleting` is part-way through the deletion). A boundary that neither kind is killed at fails that suite. `tests/workflow/test_release_faults.py` kills the whole stack (entry point, Snakemake and register job) through the supported entry point at every entry-point boundary, `marker-removed` included. It also does so at one register-job boundary of each kind Snakemake can tell apart: before the marker (`publication-started`), with the marker but no `records/register.json` (`store-published`), and with both (`register-record-written`). It also kills a release that completes its own Store while its completion phase is part-way through deleting the Observed-Only Store (`old-store-deleting`). It then asserts that the next run recovers, and fails if the code gains an entry-point boundary the suite does not crash. The same suite pauses a forced run once its build has started (`<step>-started` points in `run.execute_step`, with the test-only `OGSTORES_TEST_PAUSE_AT` and `OGSTORES_TEST_PAUSE_FILE` variables). It shows that a second run, a forced one, `--resolve-snapshot` and a dry run all see the live run's lock, and that the run then completes. It also shows that Ctrl-C, SIGTERM to the entry point, and SIGTERM to every process each restore the records byte for byte, mid-build. For a completion (#305), Ctrl-C mid-`complete` and SIGTERM to every process mid-`completion-validate` each leave the Observed-Only Store published and the build phase's records untouched, and the next unforced run resumes, `complete` from its checkpoint.

**Moving a published release to another Artifact Root** (#331). A step record names the root its step ran under: its `argv`, `planned_argv`, `inputs`, `outputs`, `record_path` and, for `register`, `published_store`. A Store Release's directory under the Artifact Root, renamed into another root, keeps its file times, so the workflow at the new root finds nothing to do, but the next `register` of its build phase compares those argv with the plan under the new root and refuses them as drift naming the old root. `tools/relocate_store.py` moves a release and its records together:

```sh
pixi run -e dev python3 tools/relocate_store.py OGS-00015 --from <old-root> --to /data/opengwasdb/stores-0.4.0 --dry-run
```

- It renames `<old-root>/<id>` to `<new-root>/<id>`, so both roots must be on one filesystem. It never copies.
- In `records/*.json` it rewrites only those six fields. A string that is `<old-root>/<id>` or a path under it moves under `<new-root>/<id>`; nothing else changes.
- `stdout`, `stderr` and every other field stay as the step wrote them, and so does `work/analyses.exclusions.json`. They are the history of what ran, and nothing checks the paths in them.
- A rewritten record is written by `run.record_text`, the serialiser `run` writes every record with. It keeps its mtime, because the workflow decides what to rerun by the order of those mtimes. A record that would not be written back byte for byte is refused, with the difference.
- `<id>/relocations/<UTC>.json` is the receipt. It holds both roots, the commit of the tool, the Store id check, each record's sha256 before and after, how many strings each field moves, and where the old root is still named, deliberately.
- The move is recoverable, because individually atomic record replacements do not make the record set atomic. The receipt is written first, with `status: started`, and only then is the directory renamed and the records replaced one by one; the receipt is marked `complete` last. If anything fails in between, some records may name the new root and some the old, and the release workflow would still find nothing to do. So any interruption, Ctrl-C included, exits 1 naming the receipt and the exact `--resume` command that finishes the move. Until it is finished, the tool refuses to start another move of the release, and never says nothing was moved. A later run that finds the receipt checks the move as `--resume` would, against the receipt's own roots. It then prints that command, or the reasons `--resume` would refuse. Receipts are named to the microsecond, and a name already taken is refused, so a move straight back never touches the first move's receipt. If the receipt itself cannot be written, nothing has moved: what this run wrote of it, and the `relocations/` directory if this run made it, are removed, and the refusal names anything that could not be.
- `--resume` checks everything before it takes the locks, and again under them, before it moves or writes anything:
  - both roots are directories, so a mistyped root gets no lock file;
  - exactly one unfinished receipt, naming this id and these roots, with its list of resumes;
  - only one of the two directories exists;
  - no `publication.json` and no staged Store;
  - `records/` holds exactly the receipt's records, each readable and each as it was or as planned.

  Only then does it rename, if the receipt is still at the old root, remove what a failed replacement left beside a record (`.<name>.relocating.<pid>`), and rewrite the records still as they were. A record added, deleted or changed since the failure, a step rerun among them, is refused with nothing changed, and that refusal does not send the operator back to `--resume`.
- The release workflow does not read the receipt. While a move is unfinished, `pixi run release` at either root treats the release as it finds it. That is a known gap, accepted because the tool holds the release's lock at both roots while it moves and fails loudly.
- It exits 2 when it refuses, having changed nothing, and 1 when a move it started did not finish. It refuses while a move of the release is unfinished, while `publication.json` or a staged Store (`store.opengwasdb.partial*`) exists, when the target exists, the roots are on different filesystems, or a run holds the release's lock at either root. It also refuses when a record names an artifact path of another root or another release, as OGS-00017's still name OGS-00016's, or names the old root in a field it does not rewrite, and when `opengwasdb info` reports another `store_id`. Without `opengwasdb` on PATH that last check is skipped, and the output and receipt say so.
- It holds the release's lock at both roots while it moves. Under them it makes every check again, the Store id included, before it writes the receipt.
- `--dry-run` makes every check and prints what would change, writing nothing.

The workflow suite moves a published fixture release with the tool and shows the release at the new root has nothing to do and its next register passes. It also moves one with a plain rename and shows that register refuses it, naming the old root. `tests/relocate-store` covers the rest of the refusals on synthetic releases. It also interrupts a move through the test-only `OGSTORES_TEST_RELOCATION_FAIL_AT` at three points: before the rename, so `--resume` starts from the old root; before the fourth record replacement; and before the receipt is complete. In each case it shows that `--resume` leaves the same records and receipt an uninterrupted move leaves, modes included. Every `--resume` refusal changes nothing, and so does a receipt that cannot be written.

**`validation.yaml` is written only by the terminal `register` step.** A failed run leaves the previous one intact.

## `workflow/Snakefile`

One Snakefile for the whole registry, not one per release. It scans `stores/*/` at parse time and wildcards on `store_id`, so Snakemake's own expansion *is* the multi-release runner -- there is no separate batch script.

Dependency wiring only, per ADR 0023. It contains no source column name, no manifest translation, and no layout branch. `get_artifact_root()` is the one configuration read: it resolves the artifact root through `paths.artifact_root()`, so the workflow never takes it from a Build Recipe (issue #126).

```text
build_manifest ──> build ──> top_hits (Ragged only) ──> rho ──> clump ──> indexed-subset-<name> ──> overview ──> validate ──> register
```

`build_manifest` is the derived build manifest's rule (ADR 0025). **It reruns when its content would change, not when its input's mtime does** (#339): its input function marks the bundle's `analyses.tsv` `ancient()` when `build_manifest_is_current` holds, so a fresh checkout or a rewrite with the same bytes schedules nothing, and a changed `analyses.tsv` still schedules it and the build phase (the published guard then refuses an unforced run). The comparison is made per job, in memory, and never writes `work/`. A content mismatch forces the rerun whatever the mtimes: Snakemake's own decision is by mtime, so for each release the run names, and every registered parent it derives from, whose `work/` outputs exist but are not current (changed content, an unreadable or corrupt sidecar, other line endings), the entry point adds the release's `work/analyses.tsv` to its internal `--forcerun` list, in the dry run, the preflight and the real run. A stale parent is rerun, never replaced: an unforced run of a published parent with changed membership is refused by the published guard. An unforced run of a published release with changed membership is refused the same way; an unpublished one rebuilds. Nothing is written while the DAG is built. Only the entry point does this: a direct `snakemake` run still decides `build_manifest` by mtime for a changed manifest (it is `ancient` only when the content is unchanged), so there a changed `analyses.tsv` with an older mtime schedules nothing. `build.yaml` and `release.yaml` are not Snakemake inputs of any rule. **Two rules together.** An unforced run reruns `build_manifest` only when its content would change. A forced named release always rebuilds, whatever its mtimes or content: the entry point adds Snakemake `--forcerun` itself (`release.forced_run_outputs`) for each forced release's build manifest, where its first step reads one, and its first planned step's record. The whole build phase reruns, and through its `register` record the completion phase of a release that completes its own Store. Only the ids `--config force=1` applies to are forced, in the dry run and the real run alike; an operator still cannot pass `--forcerun` (`UNSAFE_OPTIONS`). It runs before every observed-only build command, because `plan()` names the manifest it writes as the build step's first input. A release with a carried Column Map also has a `column_map` rule, which stages the map where the build's `--column-map` names it (#292); it writes no record, like `build_manifest`. A release that records its regions also has a `sparse_regions` rule, which copies `sidecars/sparse_regions.tsv` to `work/sparse_regions.tsv`, the file `plan()` names as its build's `--regions`; only the step that reads it depends on it, so a release that records none, and every completion phase, schedules no such job (#459). A carried not-imputed table has no rule of its own (#618). The `step` rule stages it from the bundle's bound bytes immediately before a step whose inputs name `work/not_imputed.json` runs (`resources.stage_not_imputed_for_step`), so a retry never reads a copy left by an earlier attempt. A table that is not the bound one is refused, and the step does not start. Both happen in the rule's existing pre-run check, so the rule's recorded code is unchanged. Neither that path nor the bundle's `sidecars/not_imputed.json` is a Snakemake input: `get_steps` checks the table against its binding when the release is planned, dry runs included, so nothing reruns for its mtime or its removal. A gated completion's evidence binds the staged copy's content (#627). A run whose staged copy is not the bundle's bytes restages it before the build, for every release it will build -- a dependency parent's included -- as the entry point already forces a stale derived manifest (#339): Snakemake decides by mtime, so a run would otherwise build from a copy of a table since changed (`release.stale_regions_outputs`). A two-id Reference-Completed child substitutes `complete` for `build` and takes the supported tail; completion consumes only a parent Store, so it depends on no manifest step.

A release that completes its own Store (ADR 0037) runs both phases in one run. Its build phase is the chain above. Its completion phase then starts from the build phase's `register` record, because it completes the Store that phase published:

```text
register ──> complete ──> completion-rho ──> completion-clump ──> completion-indexed-subset-<name> ──> completion-overview ──> completion-validate ──> completion-observed-view-check ──> completion-register
```

Completion-phase steps share the `step` rule, under their own `{step}` values. `completion-register` is a rule of its own, `completion_register`, which calls `register_release(..., phase="completion")`, passing `force` only in a forced run (`register.forced_completion`, below). `all` and the id's target alias depend on that record, so naming the id runs both phases. The existing rules' bodies, and the inputs of every build-phase job, are exactly what they were before ADR 0037. Snakemake's default rerun triggers compare a rule's code and a job's input set with what it recorded, so a Store built before then is not rescheduled when its bundle gains a `complete` block (#305).

Post-steps are conditional on `post` and on the selected command's Store-format support: `rho` is planned for Dense and Hybrid Stores (a Hybrid's Rho Matrix is built in its Dense Component by `build-dense-rho <hybrid release>`, #529) and refused for Ragged, `clump` is planned for every layout and needs `post.ld_stores`, and `overview` is Dense/Hybrid-only because the documented Ragged envelope excludes `overview.html`. A declared `indexed_subsets` list inserts one `build-indexed-subset` Step per declaration between those inline index steps and `overview`/`validate`, so overview reports the subsets and validation audits them. `rho` defaults off and `validate` defaults on, so a Build Recipe names only the steps it chooses differently (ADR 0027, issue #128). A two-id Reference-Completed child substitutes `complete` for `build` and takes the supported tail. Each rule's shell is the `Step`'s argv via `run.py`; each rule's output is the step's record file.

**The validate step's worker count (stores#358).** `opengwasdb validate --n-workers N` (opengwasdb#315) spreads each Dense grid's band pass across an ordered fork pool and reports exactly what one process reports, so a published Store is validated in parallel with no change to its verdict. The planned `validate` step carries `--n-workers N` with the count the release declares as `n-workers` in its `build.options`; a completion phase's `completion-validate` takes the `complete.options` count first and the build's otherwise (`plan.declared_worker_count`). `build-dense-top-hits` takes the same flag (opengwasdb#313), which an operator passes when running it by hand to add an index to an existing Dense Store (a Dense build plans no standalone step, stores#357); `build-ragged-top-hits` takes none and is planned without it. A release that declares none gets no flag, so the engine's default of one worker runs: the planner invents no count. A declared count that is not a positive integer is refused when the plan is made. The step's argv is not among those the amendment check compares (`build`, `complete` and the variant-reference stage), so a published release's plan changing here amends nothing. A Ragged or Hybrid release declaring the option is given it too: the flag is the same command's, and the engine reads it as the band-pass pool that only a Dense grid fills.

**The `rho` and `build-indexed-subset` steps use every CPU by default (opengwasdb#599, v0.42.0).**
From that engine change, `build-dense-rho` and `build-indexed-subset` run on every CPU the
process may use unless given `--n-workers N`. Each pool is capped by a quarter of the
host's available memory, and the result does not depend on the count. Before, Rho ran on
one worker (2,616 s on OGS-00011) and a subset build in one process (hm3 on OGS-00011:
4,572 s, at an 87 GiB peak). After, they took 60 s and 90 s on 224 CPUs.

The planner gives neither step the release's declared `n-workers`. `rho`'s argv is
`build-dense-rho <store>` alone, and a subset Step's argv carries its declaration's
`options` verbatim. So a planned `rho` or `build-indexed-subset` job uses the whole host,
not the one core Snakemake counts it as: no rule declares `threads`, and `--cores` bounds
only how many jobs run at once. A release that must leave CPUs for other jobs declares
`n-workers: N` in a subset declaration's `options`. It runs `build-dense-rho
--n-workers N` by hand where `rho` is concerned, since the step has no options of its own.
`splice-release` gives both its own `--n-workers`.

### Indexed Variant Subsets

An optional named Indexed Variant Subset (stores #209, epic #214) is a
Dense-only derived acceleration artifact defined by opengwas/opengwasdb ADR
0061. It is built from a maintained canonical-ALID variant list:

```text
opengwasdb build-indexed-subset STORE SUBSET_NAME \
  --variant-list hm3.alid.txt --reference-assembly GRCh38
```

A Build Recipe declares the subset in a top-level `indexed_subsets` list, and
`plan()` emits one Step per declaration before `overview` and `validate`. The
Step's record is the ordinary durable record every Step gets, so planned and
executed argv, inputs, outputs, stdout/stderr, timing, success and the
`opengwasdb` revision used are all captured; `register` requires the record and
compares executed against planned argv like any other Step.

A declaration may carry `options`, and `plan()` renders each entry into the
Step's argv verbatim (ADR 0023) in both phases, so a subset policy is declared
once and reaches the command that builds it. The registry does not interpret a
flag. It refuses only what it can prove would not arrive as the declaration
states it: an option that re-specifies `variant_list` or `reference_assembly`,
`overwrite`, and a value (`bundle.check()`) that cannot render as CLI tokens.
A `build-indexed-subset` measurement therefore lives in that Step's record and
not in the Validation Record, which `register` builds from the Store's build or
completion Step: OGS-00011's `overflow-only` count is the example, in
`records/indexed-subset-hm3.json` and `records/completion-indexed-subset-hm3.json`.

**Runtime prerequisite.** The capability first shipped in opengwas/opengwasdb
`4819a2ee` (opengwas/opengwasdb#264), a descendant of the format-0.2.0 builders.
The repository's tracked current-format runtime now provides it (stores#218; see
[the release runtime](../runtime.md)), so a subset-declaring release and every
other supported release run on the same pinned executable. Before a run that
declares a subset, `ogstores.release` (and the Snakefile `onstart` hook, for a
direct `snakemake` run) still:

1. probes the resolved `opengwasdb` for `build-indexed-subset` and refuses with
the required capability when it is absent;
2. resolves each declaration's `resource_id` under
`resources/reference-resources/<id>/resource.yaml` and hashes the declared
`variant_list` against the maintained sha256, byte size and row count. The
resources are those of the repository that holds the registry, beside the
registry root (`stores/`), not of the checkout whose code runs (stores #333):
for a supported run the two are the same, and a fixture registry carries its
own resource beside it.

Both refusals happen before the snapshot or any build work. `plan()` never reads
a resource. Separately, `ogstores.runtime.verify_runtime_for_releases` refuses a
run whose resolved runtime is not the tracked pin, is missing any subcommand a
scheduled plan names, or would complete a parent Store that is not format
0.2.0. A subset-declaring release is format 0.2.0 and its Validation Record
names the runtime commit that ran, which is the tracked pin for every supported
run. This is opt-in per release in the sense that no Store is converted or
rebuilt by declaring or not declaring a subset.

**Registry migration (stores#211, epic #214).** Every existing registered
Release Bundle with a Dense Component now declares the default `hm3` subset:
`OGS-00003`, `OGS-00004`, `OGS-00005`, `OGS-00008`, `OGS-00009`,
`OGS-00011` and `OGS-00017` (and `OGS-00010`, retired by #312). The four Ragged-only bundles (`OGS-00001`,
`OGS-00002`, `OGS-00006`, `OGS-00007`) are unchanged. The declaration is
planning metadata only: it adds no Analysis and changes no `release.yaml`
status, lineage or `analyses.tsv`, so it mints no new Store Release and rebuilds
no primary data; building the derived namespace for an already-published Store
is a deliberate capability-runtime run, not part of this migration.
`ogstores.audit_indexed_subsets` (`pixi run
audit-indexed-subsets`) prints the full in-scope list and refuses a
Dense-component bundle that is neither migrated nor explicitly opted out
(`indexed_subsets: []`), and a Ragged-only bundle that declares a subset. It
reads only `build.yaml` and the small resource declaration, so it runs in CI
without the reference root. Its scope is every registered Release Bundle under
`stores/`, which since #252 is the only home for one.

### HM3 benchmark reporting

An Indexed Variant Subset is an optional derived artifact, so a routine release
benchmark must be able to report a Store that has none without failing. That is
the contract of opengwas/opengwasdb#272's shared
`benchmarks._query_shapes.measure_hm3_extract`, and the registry-side report is
`tools/benchmarks/release-benchmark-report.py` (stores#212, epic #214):

```text
pixi run -e dev python <stores>/tools/benchmarks/release-benchmark-report.py \
  --opengwasdb-checkout /path/to/opengwasdb --all --hm3-only \
  --output docs/benchmark-output/opengwasdb_hm3_release_benchmark.json \
  --report docs/benchmark-output/opengwasdb_hm3_release_benchmark.md
```

The report measures every registered Store's `hm3` record only through that
core seam and records the core status verbatim: `measured` carries the timing
and result count, and `missing`, `not_applicable` (Ragged-only) and
`unsupported` are non-failing operational statuses. It never times a query or
reimplements classification. Where a per-Store anchor exists
(`tools/benchmarks/release-benchmark-anchors.yaml`) the core generic harness
surfaces the seven query shapes beside HM3; otherwise the shapes are marked
`not_configured` and the run continues. Because the tracked pin predates the
capability, the report is run against an explicit `--opengwasdb-checkout` and
records that checkout's git revision and the imported package's fingerprint.

**HM3 benchmark absence is operational evidence, not a Store validation
failure.** None of `missing`, `not_applicable` or `unsupported` is a
`bundle.check()` error, a Validation Record verdict, or a Release Status
change; a Store with no `hm3` subset is still a valid Store. The one loud case
is a subset that is *present and structurally valid* whose extraction raises:
the core helper propagates it, and the report does not downgrade it to
`missing`, because a broken index reported as absent is a wrong answer that
looks like a right one.

**Lineage ordering is why the DAG spans every store rather than one.** A two-id Reference-Completed child declares its parent's `register` record as an input, resolved from `release.yaml`'s `derived_from`. A per-release workflow driven by a batch loop would have to sequence parents before children by hand, and would get it wrong. Here it is a declared edge.

Resumption is Snakemake's, over the record files. `complete-dense`, and a 0.4.0 `complete-hybrid`, additionally own a checkpoint directory and a separate resume entry point (`complete-dense-resume`, `complete-hybrid-resume`). `run.execute_step` selects it when an interrupted `complete` left its checkpoint and the plan it started from is the plan now (Safety, *Completing a published Observed-Only Store*), and `register` accepts the substitution.

Scanning every store means DAG construction is proportional to the registry, which is immaterial at twenty stores and worth revisiting past a few thousand. The `index` target is unaffected either way: it depends only on bundle files, never on store artifacts, so refreshing the master list never proposes a build.

### Operator interface

```sh
pixi run release OGS-00003             # one registered release, plus any parent it depends on (workflow/release.py)
pixi run release OGS-00003 OGS-00004   # several registered releases; lineage order is resolved
pixi run index                         # regenerate master list, summaries, by-label/
```

A release target must be an ID currently registered under `stores/`; the
operator finds valid IDs in `stores.tsv`. IDs in these commands are real
targets, not placeholders. All three are targets of the same Snakefile.

> **Production note**: Workflow tests (`tests/workflow/`) are fixture-scale and run
> in temporary environments. Full production runs (such as building all seven Trial
> Store Releases via `pixi run release OGS-00001 OGS-00002 OGS-00003 OGS-00004 OGS-00005 OGS-00006 OGS-00007`)
> require raw source and reference preflight to confirm external data exists before
> execution, and must not be run until those inputs are verified.

## The master list

`stores.tsv`, `STORES.md`, every bundle's `summary.yaml`, and both `by-label/`
trees are **generated** by the `index` rule, committed, and verified in CI by
regenerating them and failing if the tree is dirty. `analyses.tsv` remains the
authority for summary values; the generated files are views that cannot go
stale.

**`index` reads git, never the artifact root.** That is the whole constraint, and it is narrower than it first appears. It does not mean the master list is limited to bookkeeping; measurements are welcome, they just have to land in the bundle when the build happens rather than be scraped off disk whenever someone runs the indexer.

Two kinds of column, and they are not in tension:

| | examples | drifts? | so |
|---|---|---|---|
| derived | `store_id`, `label`, `layout`, `status`, `build_command`, `n_analyses`, membership summary fields | yes, if hand-maintained | regenerate from bundles; CI checks |
| observed | `n_variants`, `n_associations`, store size, `format_version`, elapsed, validate verdict | no -- facts about an event that happened once | `register` writes them into the bundle at build time |

Observed values cost nothing to collect: builders already print Store
measurements and completion timing. `register` puts them in `validation.yaml`,
git records them, and `index` reads them from there -- so CI can still
regenerate the entire file, observed columns included. Analysis count is not
copied from that record: it is derived from the membership table with the rest
of the summary. The numbers become reviewable in a pull request diff rather
than being whatever the disk said last time.

This subsumes the deleted `docs/store-catalog.md`, whose per-store numbers were a stale compilation from a date months earlier and which `generate_index()` removes when it is present. A generated `STORES.md` cannot be stale.

The only thing deliberately excluded is anything whose answer changes without a commit -- whether a store still exists on disk, whether it is still readable. That is monitoring, not registry.

`stores.tsv` columns:

```text
derived   store_id  label  layout  completion_state  status  derived_from  trial
          store_uri  created_at  opengwasdb_rev  generator_command  build_command
          n_analyses  n_manifest  n_excluded  first_author  publication_pmid
          tissue  context  assigned_ancestry  sample_size  source_url
observed  format_version  n_variants  n_associations  store_bytes
          has_hm3  has_rho  has_clumps  n_top_hits  build_elapsed_s  validate_status
```

`has_hm3`, `has_rho` and `has_clumps` are `true`, `false`, or empty when the Validation Record
does not say; `n_top_hits` is the recorded mapping as compact JSON, empty while
it is `null` (#502). `bundle.observed_flag` and `bundle.top_hit_counts_text` are
the one rule for both, which the Analysis Catalog reads too.

`n_analyses` is admitted membership; `n_manifest` and `n_excluded` keep the
excluded manifest rows visible (issue #217).

`trial` is `release.yaml`'s marker, rendered `true` or `false` rather than left
empty when absent: whether a release is a Trial Store Release is the fact the
Analysis Catalog's serving policy reads, so the list says it outright instead of
leaving a reader to notice a "pilot" label (#321). `STORES.md` carries it as a
Trial column.

`completion_state` is the completion state of the Store users can query, not
the bundle's declaration (issue #307, ADR 0037). `register` records it as
`observed.completion_state` at publication, so a release that completes its own
Store reads `observed_only` while completion runs and `reference_completed`
after the swap. A Validation Record written before that field carries none: the
column then keeps the declared value, which is the state an Observed-Only
release's or a two-id child's Store was published in, except for a release that
completes its own Store, whose earlier publication can only have been the
Observed-Only one, so its row reports `observed_only`. Where the published state
is `observed_only` and the bundle declares `reference_completed`, `STORES.md`
marks the cell `observed_only (completion pending)`; `stores.tsv` keeps the bare
state so a machine reader still sees a documented value. A record whose state
contradicts its bundle otherwise -- an Observed-Only Store under a two-id
child's id -- is refused rather than published.

`store_uri` is a pure function of the identifier (`<artifact-root>/<store-id>/store.opengwasdb`, ADRs 0022 and 0030). The one-time migration-note fallback that previously preferred a legacy family-first path is removed (issue #137), so the published location is where a Store must live, resolved from deployment configuration, never a stale note.

### Readiness reconciliation (issue #217)

`readiness.py` (driven by `python3 -m ogstores.release_readiness`) renders a
reconciliation view that separates manifest, admitted, excluded and intended
bundle membership from what was actually published, and keeps each kind of
evidence on its own channel: Release Status, source acquisition, intended
membership, observed build, built membership, Reference Completion, the
required format-0.2.0 `by_variant` index, the optional HM3 Indexed Variant
Subset, Store validation, registration, format/runtime, lineage and warnings.
`missing` and `unknown` are not passes, and a candidate-generation record is
reported as a gap in Store validation rather than as a clean verdict. The
interim single-id state -- `reference_completed` declared while the
Observed-Only Store is published -- is reported as that declared order of
business on the Reference Completion, format/runtime and observed-build
channels, never as a mismatched artifact (issue #307, ADR 0037).

The manifest count is a *selection*, not intended membership: an authoritative
Source Inventory is reported separately and stays `unknown` where none is
recorded (issue #217). Built Analysis IDs are read only through the supported
core API, `read_analyses(open_store(path).analyses_path)`, which keeps Store
opening and parsing in OpenGWASDB; the registry never constructs
`analyses.tsv`, joins a filename, or touches a storage array. A built-ID
reconciliation and a committed-bundle baseline difference are reported as
separate sections, so a count is never treated as ID equivalence and a
committed baseline is never presented as proof of what is on disk. The
supported `opengwasdb info --format json` manifest metadata is a third,
separate channel.

`--info` refreshes the manifest-metadata channel and `--built` performs the
built-ID read; both are read-only and neither runs a build or a Store
validation. Historical host-side facts that cannot be re-derived from git,
including the committed-versus-published provenance mismatches and the
prospective reference-declaration gaps, live in `docs/readiness-evidence.yaml`,
rendered to `docs/store-release-readiness.md`.

Two commands per store matter, and they are different kinds of thing. The **generator command log** (`inventory.tsv` + config to bundle) is recorded by the generator into `release.yaml` as `generator.commands`. The **build command** (bundle to store) is *derived by `plan()`*, the same function the workflow renders its rules from. A hand-maintained list would be wrong within a month.

### The Artifact Root check (issue #510)

`readiness.py` and `index` read git, never the Artifact Root, so nothing they
render can say that a Store a bundle registers has gone from disk. OGS-00022
and OGS-00023 were registered `validated` on 21 October at paths that never
existed, and nobody noticed for three days. `artifact_root_check.py`, run as
`pixi run check-artifact-root`, is the one place the registry is compared with
the disk. It is not a reconcile: that word is the Store Audit's, which checks
one Store against its own records.

It reads the bundles through `readiness.discover_bundles` and every path
through `paths` (`artifact_root()`, `store_path`, `store_dir`,
`publication_marker`, `partial_store_path`, `by_label_dir`), and reports five
categories:

1. **Registered but missing**: a `built` or `validated` bundle with no Store at
   `<root>/<id>/store.opengwasdb`.
2. **On disk but unregistered**: a release directory `<root>/<id>` with no
   bundle. Only Store Release ids are release directories, so `catalog/`,
   `by-label/` and `.tmp/` are not read as releases.
3. **Status disagreement**: a Store present while its bundle is `candidate` or
   `accepted`, or `superseded` or `withdrawn`. It is reported, not judged: a
   release that completes its own Store is `accepted` while its Observed-Only
   Store is published.
4. **Broken `by-label` link**: a link under `<root>/by-label/` whose target is
   missing.
5. **Stray state**: `publication.json`, or a staged Store
   (`store.opengwasdb.partial*`, `.store.opengwasdb.partial*`, the set
   `tools/relocate_store.py` refuses to move), worded as the entry point's
   refusals and its dry run word them. When a run holds the release's lock,
   the finding names the holder. The lock is probed as the dry run probes it,
   with `release.lock_holder`: a non-blocking shared lock, taken and released
   at once, which creates and writes nothing. A `pixi run release` that tries
   its exclusive lock in that instant is refused as if a run were in progress.

A Store is present when its path exists, by `lstat`, the test the entry
point's refusal of a published release makes. A release that completes its own
Store is published twice under one id (ADR 0037), both times at that path, so
the test does not change for it.

It exits 1 when it finds category 1 or 4, 0 otherwise, and 2 when it refuses,
naming the cause and writing no report: an Artifact Root that is not a
directory, an `OSError` while reading it or the registry, a registry that is
missing or holds no bundle (every release directory would read as
unregistered), a Release Status the check's split into built, unbuilt and
retired does not cover, or a report path under the Artifact Root, through a
link or not. It never writes under the Artifact Root and never changes a bundle;
fixing a finding (rebuild, withdraw, finish a publication) is the operator's
decision. `--json` and `--markdown` write the report, which the run on the
production host commits as `docs/artifact-root-check.json` and
`docs/artifact-root-check.md`. The report records the UTC time, the host, the
Artifact Root (resolved, so a link's target is compared with one spelling of
it), the registry's `git rev-parse HEAD` and whether its tree was dirty, and
each finding with its category, Store id and Release Status.
It records no path outside `<root>/<id>`: a `by-label` link is named by its
label and its target's Store id, and a lock by its holder.

The report is its own file rather than a channel of the readiness view. The
view's `built_membership` channel compares a published Store's Analysis IDs
with admitted membership, and its `missing` there means "no published artifact
recorded" in the ledger. Presence on disk is a different question, asked on
one host at one time, and folding it in would change what that channel means.

**When to run it.** On the host that holds the Artifact Root:

- before and after any migration or re-registration that changes Artifact Root
  paths (a relocation, a move to new ids, re-registering a bundle at a new
  path), so the run before records what was there and the run after shows
  nothing was lost;
- at the finish of a Store epic, so the epic's last commit records the disk it
  leaves.

Commit the report each time. The release workflow does not run it.

### Planned and executed argv are different facts

`plan()` is rendered two ways, and they carry different amounts of the truth:

```text
build.yaml
    |
    +--> plan()                     pure: -> [Step(name, argv, inputs, outputs)]
          |
          +--> stores.tsv           renderer 1: one row, the build command
          +--> Snakefile rules      renderer 2: one rule per Step
                    |
                    +--> run.py     adds: .partial -> rename, record write, timing
                    +--> snakemake  adds: resumption, resource limits,
                                          cross-store lineage dependencies
```

So `stores.tsv` records the **planned** argv, and it is not by itself evidence that anything ran, nor that what ran matched. Those are separate facts with separate checks:

| | what it is | exists | checked by |
|---|---|---|---|
| planned argv | `plan(build.yaml)` -> `stores.tsv` | before any build | CI: regenerate, fail if the tree is dirty |
| executed argv | `run.py` -> `records/<step>.json`, with exit status, timing, and the `opengwasdb` rev actually used | after each step | `register`: compare against planned, fail on mismatch |

That closes the loop with one comparison, and catches two failure modes CI alone cannot: a step run by hand with different flags, and a `build.yaml` edited after the build. Two divergences are legitimate:
- `complete-dense-resume` substituted for a planned `complete-dense`, or `complete-hybrid-resume` for a planned `complete-hybrid` (#627), which `run.py` selects to resume an interrupted completion from its checkpoint; `register` accepts those specific pairs and records `resumed: true` rather than reporting drift.
- A `build` record from before #428, whose executed argv is the plan without its composed `--admission-record` pair. `register` accepts it, as the amendment check does (ADR 0037, amended by #428): a published Store's build phase registers again whenever a post step reruns, and the flag changes no Store data. A record that names an Admission record anywhere else, or differs by any other token, is still drift.

### No per-store `commands.sh`

An earlier draft generated a runnable `stores/<id>/commands.sh` per release. It is deliberately not in this design.

It was justified on portability -- rebuild without this repository -- but a script is not what makes a rebuild portable. The inputs are, and they are hundreds of gigabytes of source files and LD panels under the artifact root. Its other benefit, a visible diff in every command line when `plan()` changes, is already delivered twice: by `stores.tsv`'s `build_command` column, and by the golden-argv test in `tests/`.

A per-store command *log* is still wanted, but for Phase B rather than Phase A, and for the opposite reason -- see below.

## `validation.yaml`

The field-by-field format is defined once in
[`docs/release-metadata-schema.md`](../release-metadata-schema.md#validationyaml);
this section records only how the workflow produces it.

Assembled by `register` from the step records: the JSON each build command already prints, plus `opengwasdb validate`'s verdict. `n_associations`, `association_coverage` and `reference_assembly` come from that JSON under exactly those keys, with the same precedence `n_variants` and `n_analyses` use; a key opengwasdb does not print is `null`, never a derived value or one read from the Store (#322). A key present with a malformed value fails registration: `n_associations` must be a non-negative integer and the other two non-empty strings, so "opengwasdb reported something else" is never recorded as "opengwasdb reported nothing". A reported `association_coverage` must also equal the release's declaration: the builder was given that value (`--association-coverage`), so a Store at another coverage is not the Store the bundle describes, and `register` refuses it with `AssociationCoverageMismatchError`, naming the reported value and the declared one, before anything is written (#341). A record written before opengwasdb printed the key keeps its `null`: an absent key is an older runtime's output, not a mismatch.

`register` also records four facts about the Store it publishes, none of them read from the Store (#502). `store_bytes` is the size on disk of the Store being published, the staged one that publication renames into place unchanged or the one already there, summed from a stat of each file; a stat opens no Store file, so it is no Store read under ADR 0023. `has_hm3` and `has_rho` come from the publishing phase's plan and its step records: `true` when the Build Recipe plans the HM3 Indexed Variant Subset step or the `rho` step and it succeeded. A Hybrid records `has_rho` as a Dense Store does. A recipe that declares no HM3 subset records `has_hm3: false`; one that runs no `rho` step records `has_rho: null`, because a Rho Matrix built by hand outside the recipe is not recorded. `n_top_hits` is `null`, since no step prints a top-hit count, until opengwas/opengwasdb#488's `opengwasdb info --json` reports the counts; `n_variants` and `n_associations` become complete from the same command. The schema defines each field and its `null`.

The verdict is read from `opengwasdb validate --format json`, which the planned validate step requests (opengwasdb#175). It prints one object, `{"ok", "errors", "warnings"}`, to which opengwasdb v0.6.0 adds `findings` (opengwas/opengwasdb#378): one `{"rule", "severity", "target", "message"}` per record of the run, each error, warning and skipped rule, from which `errors` and `warnings` are projected. The record follows from `ok`, `errors` and `warnings` exactly:
- `status` and `checks.store` are `failed` when `ok` is false, `passed_with_warnings` when `warnings` is non-empty, and `passed` otherwise;
- `warnings` and `errors` are those two lists, as printed;
- a plan with no validate step records `not_run`.

`register` accepts only what the CLI can print. stdout must be exactly that one object, with no other output and no other key, a boolean `ok`, and lists of strings. Both shapes are read, the three keys an engine before v0.6.0 prints and the four from v0.6.0, so the records of Stores validated before the pin moved stay readable. `ok` must be true exactly when `errors` is empty. When `findings` is present it must be a list of objects with exactly those four keys, every value a string, `severity` one of `error`, `warning` and `skip`, and `rule` and `target` non-empty; and `errors` and `warnings` must be exactly its error and warning messages, in order, because the CLI prints all three from one record list. A skipped rule is in neither list and moves no verdict: it is the engine's report that a rule had nothing to judge (its ADR 0074), and `validation.yaml` does not record it. The record's `exit_code` must be an int and `success` a bool; a bool or float exit code is refused by type, because it would compare equal to 0 or 1. The step must have exited 0 and succeeded exactly when `ok` is true. Any other record is refused with `ValidateVerdictError` and nothing is written: malformed, extra, coerced or self-contradictory output, such as `ok: true` with an error. Text output is never searched for the word "warning" (#195).

The record describes this run and no other. `register` replaces the bundle's previous `validation.yaml`; it never merges with it. The old record's `checks`, `warnings`, `errors` and `reports` describe another run, and republishing them under a new `validated_at` would present them as current (#195).

The one thing kept is the accepted bundle's Phase B acceptance evidence, in a separate `acceptance` block:
- from a candidate record, every block it holds verbatim, dated, with the commit it came from, except the fields describing the generator's own run (`status`, `validated_at`, `validator`, `build_environment`, `observed`, `errors`). `register` names no generator's evidence, so a new kind is carried unchanged (#250). The engine the candidate's Analyses were resolved with survives as `resolver_engine` (`opengwasdb_commit`, `opengwasdb_version`, from the candidate's `build_environment`), and a record naming no commit gives none (#253);
- from a previous `register`-written record, its `acceptance` block as it stands.

Nothing in the block feeds `status`, `checks.store`, `warnings` or `errors`, with one exception: when the phase was built by another engine than `resolver_engine` names, `register` adds a warning naming both commits, and `status` (not `checks.store`) becomes `passed_with_warnings` (#253). The candidate record's commit comes from `register.committed_revision()`, which the Snakefile calls before `register_release`; `register_release` itself spawns no subprocess.

`build_environment` names the engines the phase's step records ran, each commit and version from that executable's own install, never from the `opengwasdb` on `PATH` when `register` runs (#253). `opengwasdb_commit` and `opengwasdb_version` name the engine that wrote the Store, from the Store-producing step's record, so for a phase run under one engine they mean what they always meant. `engines` lists every engine the phase used, in plan order, each as `opengwasdb_commit`, `opengwasdb_version` and the `steps` it ran; a record naming no engine is listed under `unavailable`, not left out. A phase may use more than one engine of the same Store format: `validate` re-run, or an Indexed Variant Subset, `rho` or the overview added, after the engine moved (#410). `validator.version` names the engine that ran `validate`. A record written before #410 carries no `engines` and is not migrated. OGS-00011's, written before #253, names the engine on `PATH` when its completion phase registered, `44f25a96`; its step records name three engines, `70340e0` for the build phase, and `bc22e84` and `44f25a96` for the completion phase.

`register` also compares each record's executed argv against `plan()`'s planned argv and fails on drift, per "Planned and executed argv are different facts" above. It records; it does not otherwise judge. This repository does not decide whether a store is scientifically sound — it captures what `opengwasdb` reported and who accepted it. The one judgement it now makes about that report is the coverage mismatch above, and it is a comparison of two of the registry's own facts — what the release declares and what the builder says it wrote — not a verdict on the science.

The record's top-level `status` is the release-level verdict, and the generated master list publishes that value and no other. A per-check entry in `checks` describes one check and cannot override the record: a record reads `status: failed` precisely when a check failed, and publishing the passing check in its place is the "wrong answer that looks like a right answer" CONTRIBUTING names as the worst outcome. A release with no Validation Record publishes an empty verdict.

**A rewritten release's record** (#533, [ADR 0043](../adr/0043-a-rewritten-release-is-published-through-the-registry.md)) is written by `ogstores.publish_rewrite`, not `register`, in the same shape:
- **Verdict.** `status`, `checks.store`, `warnings` and `errors` are this run's `validate --format json`, read as above. A published record never holds an error, and holds only recorded deviations and carried warnings as warnings (Safety, *Publishing a rewritten release*).
- **Engines.** `validator.version` names the engine that ran `validate`, and `build_environment` the one that ran the rewrite, with both in `engines`.
- **`observed`.** It is the replaced record's, carried, because the rewrite answers every question its source does: the engine's digest proof refuses it otherwise. `format_version` is read from `opengwasdb info`, `store_bytes` is measured from the staged release, and `validate_status` is this run's. `build_elapsed_s` is the sum the schema defines: the replaced record's, plus the rewrite's and this validation's elapsed seconds, or `null` when the replaced record's is. For a `--convert-legacy` conversion, `n_associations` and `n_top_hits` are `null`: it masks every association whose SE is above 65,504, so the build's counts no longer describe it, and nothing reports the new ones.
- **Kept and added.** `acceptance` is passed on, and `replaced` names the archive. A `rewrite` block names the command, the new and source `release_id` and `format_version`, `convert_legacy`, the `deviations` (the recorded rules the validator reported as warnings) the `carried_warnings` (the messages of warnings the replaced record already carried, apart from the deviations) and the `legacy_warnings` (the listed rules' warnings on a release built before them, each named "legacy, accepted").
- **Release Status.** It is left as it is.

## Tests

The checks cover the things this repository is responsible for:

1. **Every Release Bundle satisfies `bundle.check()`** and Manifest Generation's
   own rules (#250). The CI gate discovers
   bundles dynamically, reports all errors per bundle, and accesses no Store or
   Release Artifact. Retired Analysis columns are fixture-tested against the
   pinned upstream list rather than a registry-owned copy.
2. **`plan()` argv is correct.** Golden argv per store, ~5 steps each, no fixture stores required.
3. **Conditional branches and resumption.** Rho off, no completion child, partial record sets produce the right step set.
4. **A failed step cannot damage a live store or a good `validation.yaml`.**
5. **Records merge into `validation.yaml` correctly**, and `register` fails when a record's executed argv differs from the planned argv — except for the `complete-dense-resume` and `complete-hybrid-resume` substitutions, which it accepts and records.
6. **The builder never sees an excluded row.** `tests/manifest/` asserts the regression directly: the manifest a planned build step consumes is the derived file, and an `exclude_from_build: true` `analysis_id` is absent from it while the bundle keeps the audit row. It also covers re-densified `analysis_index`, preserved columns and order, pass-through, and each loud failure mode.

Fixture-scale end-to-end runs stay, as *one* smoke test. Source formats, store contents, layouts, queries and scientific invariants are tested once, in `opengwasdb`.

## Upstream dependencies

The upstream prerequisites on `opengwasdb` `dev` (merged in PR #178 / epic opengwasdb#177) and pinned in this repository via #106:

| Issue | Status | Role in Store Release workflow |
|---|---|---|
| [opengwasdb#170](https://github.com/opengwas/opengwasdb/issues/170) | Closed on `dev` | Dense and Hybrid releases — canonical `analyses.tsv` names |
| [opengwasdb#172](https://github.com/opengwas/opengwasdb/issues/172) | Closed on `dev` | Ragged SSF releases — canonical `analyses.tsv` names (`sample_size`, `source_file`) |
| [opengwasdb#173](https://github.com/opengwas/opengwasdb/issues/173) | Closed on `dev` | BESD releases — `--analyses` Analytical/Attribution Metadata overlay |
| [opengwasdb#174](https://github.com/opengwas/opengwasdb/issues/174) | Closed on `dev` | Dense/Hybrid `--source-reader-capability` and `--source-assembly` CLI defaults |
| [opengwasdb#175](https://github.com/opengwas/opengwasdb/issues/175) | Closed on `dev` | Machine-readable `--format json` in `validate` and `info` for `validation.yaml`; the planned validate step passes it, and `register` reads its verdict (#195) |
| [opengwasdb#176](https://github.com/opengwas/opengwasdb/issues/176) | Closed on `dev` | Phase B — `estimate-phenotype-sd` CLI over canonical manifests |

All layouts (Dense, Hybrid, Ragged SSF, and BESD) are unblocked on `opengwasdb@dev`. The active pin in `pixi.toml` ([opengwasdb-stores#106](https://github.com/opengwas/opengwasdb-stores/issues/106)) brings these capabilities into the workspace environment.

### The pinned current-format runtime (stores#218, #253)

Since stores#218 the active pin is an immutable core revision, and since #253
`pixi.lock` is the only place it is written: `pixi.toml` follows opengwasdb's
`main`, and `pixi run engine-update` moves the lock. [The release
runtime](../runtime.md) says how it is read, moved and checked, and what
upgrading it does not do; this specification does not repeat the revision, so
a move cannot leave it stale. Only a step that continues another engine's
output is held to that engine: an interrupted `complete-dense` resumes only
under the engine its start record names. Every other step may run under a
newer engine that writes the same Store format, so re-running `validate` or
adding an Indexed Variant Subset after `engine-update` needs no rebuild, and
`register` records every engine a phase used (#410). The active pin carries
the format-0.2.0 builders, the required Ragged/Overflow `by_variant/`
index, Indexed Variant Subset support, the shared HM3 benchmark seam and the
bounded Dense-validation memory work. `pixi.lock` resolves it with Python 3.12,
`zarr>=3.4,<4` and `numcodecs>=0.17`.

Two consequences are contract, not incidental:

- **Reference Completion needs a compatible Observed-Only parent.** The serving
  0.3.0 writer completes a `0.2.2`, `0.2.3` or `0.3.0` Store (a `0.3.0` one may be a
  rebuild or a published rewrite, ADR 0043, #527), the format every builder and completion
  writes since indel ALIDs spell the reference allele first (opengwas/opengwasdb
  #381, ADR 0079; ADR 0038 §4). A `0.2.1`, `0.2.0` or `0.1.0` parent is readable
  but not completable until it is rebuilt or rewritten to `0.3.0` (ADR 0043). The runtime guard refuses the run before any write when a
  *scheduled* `complete` job would consume such a two-id parent, and directs the
  operator to [the release runtime](../runtime.md): the parent is **rebuilt**
  with this engine, or rewritten to `0.3.0` and published with `publish-rewrite`
  (ADR 0043). A rewrite that records `variant_table.indel_order` is the limit: it is
  refused for own-id completion (below) and awaits a rebuild from source. The accepted
  list in the refusal message is `0.2.2`, `0.2.3` or `0.3.0` (#527). The Stores this affects are listed there (OGS-00006, -07,
  -24, -25 and -26, built at `0.2.1` by engine 0.9.0, and every `0.2.0` and `0.1.0` Store, which that page lists by id);
  their data and records are unchanged. The serving guard accepts a same-run
  `build` or `complete` for a separate parent. With a 0.4.0 writer, a reused
  parent must report format 0.4.0 and `completion_state: observed_only` in
  either lineage. A preceding `build` supplies a fresh Observed-Only
  parent. On retry at ordinary registration, the guard checks the staged
  `store.opengwasdb.partial` directory when it is the Store the register job
  will publish. The guard refuses a missing parent with no eligible producer,
  and a schedule that also completes a distinct parent or publishes its
  completed Store, before snapshots and Store-writing jobs (#572). Every
  completed-release build ticket must supply a rebuilt parent.
  Bumping the runtime does not rebuild or requalify a
  published Store. [ADR 0034](../adr/0034-indexed-variant-subsets-in-release-planning.md)
- **Inner chunks name the format's shape, and must tile the decided shard.**
  `--chunk-variants` / `--chunk-analyses` name the inner chunk; their defaults
  are `[1000, 64]`, and the shard `[100000, 1024]` is fixed and not exposed. On
  an axis at least as long as the shard, the inner chunk must divide it, so a
  wrapper must not pass `--chunk-analyses 1000` for a release with 1,024 or more
  Analyses; omit it and take the default. No committed Build Recipe passes an
  inner-chunk option.

## Phase B — what produces a bundle

Manifest Generation is the `manifest_generation` package under `src/manifest_generation/` (#249): the shared candidate workflow and emitter at its root, per-Source-Provider connector code under `providers/`, and each generator's configs and reviewed inputs under `resources/generators/<generator>/`. Each Release Bundle records the commands it ran in `release.yaml:generator.commands`. The GWAS Catalog eur-hybrid family now has an implemented, resumable candidate workflow (`src/manifest_generation/generate_candidate.py`, issue #153); `workflow/generate.smk` wires its stages as an optional coarse DAG. The five rules below fix that boundary; everything inside it is open.

### Phase A and Phase B are separate workflows

They meet at the accepted Release Bundle and share no DAG. Phase B may well use Snakemake too -- acquisition is genuinely DAG-shaped, with per-file downloads, checksums and filtering -- but as `workflow/generate.smk` with its own entry point; the GWAS Catalog candidate workflow uses it only for coarse stage wiring, and its operator entry point is `pixi run generate-candidate` (issue #153).

The reason is not that one graph would be complex. It is that **the accepted bundle is a boundary only because a human froze it.** Span both phases with one DAG and Snakemake will correctly, silently, regenerate a bundle and rebuild a 71 GB store because a generator config changed upstream. The acceptance gate stops existing, and with it the property the whole of Phase A rests on: that its inputs are fixed.

Their outputs also live in different places and are reviewed differently. Phase B writes into git and is reviewed in a pull request; Phase A writes to the artifact root and is reviewed through `validation.yaml`. And their iteration shapes are opposite: a generator is rerun twenty times while selection is tuned, a build is run once for thirteen hours.

### Why Phase B needs a recorded command log and Phase A does not

| | how the commands are known | so the record is |
|---|---|---|
| Phase A | *derived* from a declarative `build.yaml` by `plan()` | regenerable, CI-checkable, verified against `records/` |
| Phase B | *not derivable* -- family-specific imperative code calling several scripts in sequence | must be **recorded as it runs** |

`release.yaml` now holds `generator: {version, commands}` -- an executed command log (a list), because generation calls acquire, select, assign-ancestry, estimate-SD and emit in turn and a single command string is wrong as soon as more than one step runs (issue #136). The previous `generator.name` path and a family-first `--config=...` argument pointed at files that no longer exist and were corrected in the same change. That is the per-store script that Phase A does not need, and it is a log rather than a prediction.

### The five fixed rules

**Phase B is a separate workflow, meeting Phase A at the accepted bundle** — above.

**Phase B owns every `analyses.tsv` column, including Ancestry Assignment and effect-scale resolution** — see "Phase A never writes `analyses.tsv`", and "Who implements the statistics" below.

**A generator's only output is a bundle directory. It never builds a store.** The four copy-pasted `resources/generators/lib/source-formats/*/build-store.py` adapters that reached a builder directly are gone; under ADR 0023 nothing but the workflow may.

**Acquisition is separate from selection.** Acquisition is per Source Collection and is the expensive resumable part. Selection is per Store Release. The Source Collection is a grouping string recorded on the release, not a directory (ADR 0028).

**Every generator emits through one emitter** (#248, ADR 0035). `src/manifest_generation/emit.py` is the only code that writes a candidate into `stores/<id>/`. The shared pipeline builds a `CandidateBundle` and calls `emit()`. A directory rendered elsewhere can be emitted with `python3 -m manifest_generation.emit <id> --from <dir> --command ...`; anything a bundle does not hold is refused. No generator config names a path outside `stores/` for the *emitted* bundle; a Work Root may be external, such as a release config's `/data/opengwasdb/work/...` `output.work_root`. The emitter:

- writes every YAML document in one style, with `status: candidate` and `generator.commands`, and refuses a rendered status or command log that disagrees;
- stages the bundle under `stores/.staging/<id>/`, checks it against the Release Bundle contract with lineage resolved in the real registry, and writes `summary.yaml`;
- swaps it into `stores/<id>/` in one step, and only over nothing or an earlier candidate;
- holds `stores/.staging/<id>.lock` throughout, so two emits of one id never mix.

```text
resources/inventories/<id>.tsv discovered upstream analyses, once acquisition
                               produces one at scale (ADR 0024). The contract,
                               the readiness vocabulary and the freeze/preflight
                               commands are in resources/inventories/README.md;
                               the code is
                               src/manifest_generation/source_inventory.py.

resources/generators/<generator>/
    README.md                  the exact commands
    release-<label>.yaml       the release config: identity, Selection, Build Recipe shape
    connectors/                the Source Metadata Table and Acquisition Manifest it freezes
    generation-*.yaml          what a run recorded
```

A generator's directory is scoped to its historical family slug (ADR 0028); the code that reads it is the shared pipeline, and a source plugs in through the connector files, not through code the pipeline calls (ADR 0036). This resolves the old `resources/generators/<source-format>-<layout>/` naming collision, where one directory served two families and grew a configuration system to tell them apart.

Manifest Generation has the same shape as the build workflow: freeze, resolve through `opengwasdb`, decide the release policy, render, emit.

### The Source Inventory seam

Selection starts at a **frozen Source Inventory**, not at a glob over an acquisition mirror (issues #151, #283). A Source Collection's acquisition writes an **Acquisition Manifest** and its metadata adapter a **Source Metadata Table** ([source connectors](source-connectors.md)); the shared freeze reconciles the release config's **Selection** of the table against the manifest and writes the inventory, with both connector files' selected rows frozen beside it. `resources/inventories/README.md` is the contract; `src/manifest_generation/source_inventory.py` owns the readiness vocabulary (`ok` and `already_present` are ready, nothing else is).

Two operator commands sit at this seam, both take a release config ([release config](release-config.md), #287), and both are cheap:

- `pixi run inventory-freeze --config <release config>` writes the frozen snapshot, its frozen connectors and a provenance sidecar recording the Selection, both connectors' checksums and the duplicate-content groups awaiting review. It never overwrites a snapshot;
- `pixi run preflight --config <release config>` re-derives the plan from a frozen snapshot and the release config — per-status counts, ready count/bytes and design split, planned method tier per study design, expected exclusions, duplicate groups, Reference Resource presence, requested cores, work root and free space — reading only the inventory, small per-Analysis metadata and filesystem metadata, and refusing a snapshot not frozen for the config's Source Collection and Selection, or whose frozen connectors are gone or no longer have the sha256 its provenance records, or whose frozen acquisition is not filtered to the config's region policy ([source connectors](source-connectors.md#region-filtered-acquisition)). It never opens an association body and never checksums the source corpus. This inventory-readiness gate is distinct from Store Release Build's preflight and from a **Rehearsal Run** (`CONTEXT.md`).

A snapshot is frozen so membership cannot move underneath a proposal: re-freezing after further acquisition, or for a changed Selection, creates a new snapshot id, and the config is repointed deliberately. Duplicate source content across accessions is reported for a human decision rather than collapsed.

### Who implements the statistics

Phase B must *interpret* source statistics — it cannot emit a meaningful `analyses.tsv` otherwise. The line is not between interpreting and not interpreting; it is between deciding and computing:

> If two Store Families computing something differently would be a bug, `opengwasdb` implements it. Otherwise Phase B does.

| | example | owner |
|---|---|---|
| which Analyses, and which method tier applies | FinnGen's endpoint categories; choosing `estimated_from_beta_distribution` for a source with no AF | Phase B |
| the computation | phenotype-SD estimation, allele alignment to a reference, AF extraction at sites | `opengwasdb` |
| the acceptance policy | the SD-disagreement tolerance, and whether a failure blocks the release | Phase B |

There is no catch-22 requiring a Store to exist first. `opengwasdb.readers.interface` already declares source reading for pre-build annotation — "extracting allele frequency and standard error at a requested set of sites for annotation (ancestry assignment, phenotype-SD estimation)" — and `assign-ancestry` is the working example: a raw source manifest in, a resolved `SourceReader` per row, annotated metadata out, no Store involved. `opengwasdb.build.phenotype_sd.estimate_phenotype_sd` likewise already implements every computed ADR-0029 tier, and already specifies that method selection is caller-supplied rather than inferred.

Deferring instead -- building first and correcting the Store afterwards -- is not available. `stored_se = original_se / original_sd` is applied at write time (since opengwasdb#366, by one seam for every builder, ADR 0084; before it the Ragged builders did not apply it), so a Store built without the SD holds wrong standard errors, and there is no rescale operation: Stores are immutable (ADR 0004, ADR 0007) and Reference Completion writes a new one. It would also mean building every candidate to discover which are unusable, when `GCST002047`'s odds-ratio beta column and `GCST003566`'s inverted EAF are both detectable from the source.

That CLI wiring is provided upstream by `estimate-phenotype-sd` ([opengwasdb#176](https://github.com/opengwas/opengwasdb/issues/176)), now available on `dev` and active via #106; Manifest Generation must invoke the upstream CLI command rather than keeping local estimation shims or per-family connectors. The previous `src/manifest_generation/phenotype_sd_estimate.py` was a 47-line shim taking JSON arrays on the command line, which forced each family to open source files and extract `se`/`af`/`beta` itself; that is how `resources/generators/lib/effect_scale_validation.R` grew to 562 lines, of which roughly 60 are the acceptance policy that genuinely belongs here and the rest re-implements reference-panel access and allele harmonisation `opengwasdb` already owns. That shim has since been deleted (#282): nothing imported it, no task or workflow step ran it, and the upstream CLI is the one route.

### The shared pipeline (issues #153, #287)

Manifest Generation is one pipeline fed by source connectors (ADR 0036), first
written for the EBI GWAS Catalog `hybrid__European` release (#153) and run for
any release config since #287. It is deliberately thin: it turns a frozen
Source Inventory into a candidate Release Bundle by invoking OpenGWASDB for the
statistics, and it never builds, validates or registers a Store (ADR 0012,
ADR 0017). One operator entry point runs every stage:

```sh
pixi run generate-candidate OGS-00011 \
  --config resources/generators/gwas-catalog-eur-hybrid/release-eur-hybrid-full.yaml \
  --cores 64
```

The stages, and what they do not do (`--stage <name>` runs one; a later stage
run alone repeats the in-memory steps it needs, never `freeze`, `preflight` or
`resolve`):

| Stage | Reads | Writes | Never does |
|---|---|---|---|
| `freeze` | the release config's connector files and Selection | the frozen inventory, its frozen connectors and provenance, when absent; `<work-root>/<id>/freeze/<snapshot>.json` | overwrite a frozen snapshot, or accept one frozen for another Selection |
| `preflight` | frozen inventory, provenance, config, filesystem metadata | `<work-root>/<id>/preflight/<snapshot>.json` | open an association body; checksum the corpus |
| `prepare` | frozen inventory, frozen Source Metadata Table, the Canonical Trait Mapping Table and its `assessed.tsv` | `<work-root>/<id>/resolver/analyses.tsv` | reconstruct a source path or re-select membership; accept an Analysis new to the Store whose phenotype label has no term and was never assessed for one; look for a term itself |
| `resolve` | the resolver manifest, and the declared liftover chain's bytes (checksummed against its declaration) | records in the Source Collection's Resolution Area; `<work-root>/<id>/resolver/{index.json,resolve.log,resolution_receipt.json}` | load a reference, fork a worker, or compute ancestry/SD here |
| `verify` | the records the receipt names | nothing | accept a missing, stale, edited or duplicate record, or one outside the Selection |
| `render` | records, frozen Source Metadata Table, the Canonical Trait Mapping Table, config | Trait Ontology Mapping, then the release policy, then `<work-root>/<id>/bundle/` | compute a statistic; write into `stores/`; carry files filtered to another region policy; declare a completion phase the config has not qualified and activated |
| `emit` | the rendered bundle | a staged bundle, then `stores/<id>/` | build, validate or accept a Store; write a non-`candidate` status |

**Ontology terms are looked for by default (#161, ADR 0021).** Between `freeze` and
`prepare`, run `pixi run -e curation map-traits --config <release config>` and commit
what it changes. It is the only step that calls a model. Each phenotype label it
assesses ends in the Canonical Trait Mapping Table or in `assessed.tsv` beside it
(`trait_label`, `outcome`, the best term found and the round that looked), and
`prepare` refuses a label in neither. See the
[resource's README](../../resources/reference-resources/canonical-trait-mapping-efo/README.md#assessed-by-default).

**Reference completion (#340, ADR 0037).** A release whose `build` block says
`completion_state: reference_completed` declares a `completion` recipe in its
release config ([release config](release-config.md#completion)): the
`complete-dense` flags and the LD panel it completes against, with the owner's
`qualification` and `activation` of that panel kept apart from the `status` its
Reference Resource declares. Only a Dense release declares one here: ADR 0037's
Observed-View Check also covers the Dense Component of Hybrid Stores, so Hybrid
completion is unported work rather than something the contract forbids.

`render` decides the recipe's place in the bundle, and it is the only place the
decision is made:

- a reference that is `qualified` and `active` emits `build.yaml` with
  `completion_state: reference_completed`, the `build` block byte-identical to
  the one an Observed-Only release gets, and a `complete` block whose `ld-panel`
  is the declared Reference Resource's location and whose `ancestry` is its
  declared ancestry. `release.yaml` claims no `derived_from`: one id is
  published twice, its Observed-Only Store first and its completed Store to the
  same path (ADR 0037);
- any other reference emits the Observed-Only bundle, unchanged, and records
  the reason twice: `release.yaml`'s notes say the recipe is blocked and name
  the qualification and activation, and `validation.yaml` carries
  `acceptance.completion_reference` with `blocked: true`, as #312's OGS-00009
  recorded its qualified one. The stages print the same sentence, so an
  operator who meant to complete is not left guessing.

The panel is a Reference Resource like any other the release declares, and a
*qualified, active* reference makes `preflight` require it present before
anything is rendered. A blocked one is never opened, so its panel is not
required and the Observed-Only bundle is still emitted where no panel exists. A
config that declares a non-Dense layout, a `complete-dense` flag naming the
panel, `reference_completed` with no recipe or `observed_only` with one, or the
retired `completed_store_id` keys is refused when it loads, not when the bundle
is emitted -- and so is a *qualified, active* reference whose declaration is
missing, records no `status`, or completes an ancestry other than
`release_policy.selection_superpopulation`. A blocked reference is never opened,
so none of that applies to it.

Re-running a stopped run repeats nothing costly: `freeze` finds the frozen
snapshot and `resolve` reuses every record whose fingerprint still matches.

The resolver is passed `--column-map PATH|NAME` and, for a declared liftover chain, `--chain-file` (#292); their checksums join the settings digest and the receipt's resolution contract ([the binding](../release-metadata-schema.md#column-map-binding), [release config](release-config.md#column_map)). The chain's is the checksum its Reference Resource *declares*, not one read off the host: composing the settings and their digest reads no liftover chain file, so a release configured with a chain under `/data` composes on a CI runner that has none. The `resolve` stage therefore checks the chain's bytes first, before it composes anything or starts the resolver: an absent file, or one whose `sha256` is not the declared one, refuses the run by name.

The resolver subprocess is `opengwasdb resolve-analyses` (opengwasdb#208). It
owns the process pool, the single genome-scale reference load, and the atomic,
fingerprint-aware per-Analysis checkpoints. It parallelises by worker
processes, so it runs with `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`,
`MKL_NUM_THREADS` and `NUMEXPR_NUM_THREADS` set to 1 unless the operator has set
them: unlimited, each worker's numerical libraries start a thread per core
(#300). The registry pins that resolver by
immutable commit in `pixi.toml` rather than vendoring it (ADR 0023).

**`--resolver` is verification-only.** The hidden flag runs another resolver
executable in place of the pinned one: the hermetic tests' fake resolver, or
the resolver a past run's records were made with. The OGS-00011 regeneration
(#287) used it to resume records whose fingerprints carry opengwasdb `a0656c0`
while the pin was `4e92256`, which would otherwise re-resolve every Analysis. The
receipt records the override (`resolver.override`: the executable's `path` and
`sha256`, beside the version and git hash its index reported), and `emit`
refuses such a receipt into the repository's own `stores/`: a verification run
emits into a temporary `--registry-root`. A receipt into `stores/` must record
`resolver.override: null`; one without the key -- written before #287, or
stripped of it -- is refused there too, and re-running the `resolve` stage
rewrites it while reusing every matching record. A relative `--resolver` path
is resolved once, against the caller's working directory, and that absolute
path is both the one run and the one recorded.

**Resolution Records are kept per Source Collection (#284, ADR 0036).** A
Resolution Record belongs to the Analysis, not to a Store Release, so a Trial
Store Release, a full release and each ancestry split of one collection share
them. The `resolve` stage resolves into the Source Collection's Resolution
Area under the resolution root. The root is deployment configuration, resolved
as the Artifact Root is: `--resolution-root`, else `OPENGWASDB_RESOLUTION_ROOT`,
else `ogstores.yaml`'s `resolution_root` (`/data/opengwasdb/work/resolution`),
else the same built-in default. A release config cannot name it
(`output.resolution_root` is refused), so two releases over one collection
always find the same area and the same lock.

```text
<resolution-root>/<source_collection_id>/       the Resolution Area
  .lock                       flock held by the resolving run and its resolver
  checkpoint/<settings-digest>/
                              resolve-analyses' records directory for one set
    <analysis_id>.json          of resolver settings: the latest record per
    index.json                  Analysis, and the last run's index only
  records/<analysis_id>/<fingerprint_digest>/<record_sha256>.json
                              kept Resolution Records, write-once
  evidence/<sha256><suffix>   kept copies of the receipts and preflight reports
                              an Increment names, write-once (a later resolve
                              rewrites the Work Root's, never these)

<work-root>/<store-id>/       this Store Release's Work Root
  preflight/<snapshot>.json
  resolver/analyses.tsv       this Selection's resolver manifest
  resolver/resolve.log
  resolver/index.json         the resolver's index for this run
  resolver/resolution_receipt.json
```

- **Reuse is automatic, and the resolver decides it.** Every run invokes the
  resolver with `--resume`; the candidate entry point has no switch for it and
  refuses `--resume`. The resolver skips an Analysis whose existing successful
  record carries the fingerprint this run would produce, and re-resolves one
  whose file (path, checksum, size or mtime), references (ancestry reference
  and its declared build, group map, extraction panel, Variant Reference,
  reference-AF resources),
  settings (method tier, sample size, gates, MAF and INFO requests) or tool
  revision changed. A `controlled_failure` record is re-run on every run, as
  the resolver has always done; nothing else is.
- **One checkpoint per set of resolver settings.** A checkpoint holds one
  record per Analysis. If one checkpoint served every setting, a Selection
  resolved under other settings would evict another's records, and its next
  run would re-resolve them into new records (the resolver's timings differ)
  for an unchanged fingerprint, so two Stores could name different records of
  one measurement. So the run resolves into `checkpoint/<settings-digest>/`. The
  digest covers the flags `resolver_settings` passes (everything but the
  manifest, records directory and worker count), the content checksum of each
  file they name -- the checksum a Reference Resource declares where one does
  (the liftover chain), so composing it reads no host file that is declared --
  and the installed resolver's identity; it is recorded in the
  receipt as `resolver.checkpoint_digest` (a receipt written before 27 December
  2026 records it as `resolver.settings_digest`). Since then `settings_digest`
  is the same digest without the resolver's identity, marked
  `settings_formula: 2`: the settings an Increment must match exactly, while
  its build is compared on its own (ADR 0045, 27 December amendment). A
  receipt without `settings_formula` is checked by the old formula, with the
  build its own contract records. The checkpoint digest is only a routing key: the
  resolver still checks every Analysis's full fingerprint, so a setting the
  digest misses causes a re-resolve, never a wrong reuse. Per-Analysis inputs
  (file, method tier, sample size, MAF and INFO requests) are not in the
  digest. Two Selections that disagree on them for one Analysis share a
  checkpoint and re-resolve it, while the kept records of both survive.
- **A record is kept, never replaced.** After accounting its records, a run
  copies each of its Selection's records into `records/`, addressed by
  fingerprint digest and checksum, through an exclusive temporary, a rename and
  a directory sync. An existing kept file must hold the same bytes; a
  difference is refused. A receipt never names a checkpoint file.
- **One run at a time per collection.** A checkpoint's `index.json` is one file
  and its records are written in place, so two runs sharing an area would
  interleave. The `resolve` stage takes an exclusive, non-blocking `flock` on
  `.lock` and refuses a second run at once, quoting the holder. The locked
  descriptor is handed to the resolver subprocess, so the lock is held until
  both the run and its resolver have exited: a killed run cannot let another
  run interleave with its still-running resolver. Nothing removes the lock
  file; the kernel releases the lock when the last holder exits. The area must
  live on a filesystem that honours `flock` across every host running
  Manifest Generation: a local filesystem, or NFS with locking. `/data` on the
  generation host is XFS (`stat -f -c %T /data`), a local filesystem. `verify`
  and `emit` read only kept records and take no lock.
- **Store Release Build reads nothing here.** A record reaches a Store only
  through the emitted bundle; `tests/packaging/test_boundary.py` refuses any
  reference to the Resolution Area from `src/ogstores`, `workflow/Snakefile`
  or `workflow/release.py`.

**Canonical resolver manifest.** The manifest is derived from the frozen
inventory's *exact* `data_file` paths — no filename is reconstructed from an
accession — with the per-design method tier from `defaults.by_study_design` and
the total N from the Source Metadata Table frozen beside the inventory, which
the provenance checksums (#287). Every per-Analysis metadata value the bundle
carries comes from that frozen table, with the release config's `defaults`
filling the collection-wide ones (`source_genome_build`, `license`,
`publication_doi`, `consortium`) where a cell is blank. Each manifest row
declares that `source_genome_build`, and the resolver is passed the Ancestry
Reference Panel's `genome_build` from its `resource.yaml` as
`--reference-build`: the pinned resolver takes no build on trust
(opengwasdb#277), so a missing one is refused rather than guessed, and no
`--source-build` fallback is passed. Reading the table is a join on an
already-frozen Selection, never a second selection: membership is still the
inventory's. An inventory frozen without its connectors (the pre-#283
candidate-table freeze) is refused.

Each row also declares `p_value_test`, the test the source's `p_value` comes
from (opengwasdb#371, ADR 0085). The engine requires the column, with no default:
it refuses `mr_mega` unread and skips its p-value check for `joint_2df`. The value
is the one `release_policy.p_value_tests` lists, else `wald_1df`. An Analysis whose
Source Trait Label names a 2-df test or MR-MEGA and that the table does not list
is refused when the manifest is derived. A row's `maf_threshold` is
`release_policy.maf_threshold_overrides`' value where the Analysis is listed
there.

**Record accounting.** `verify` fails, and `emit` refuses before anything
replaces a prior candidate, when a selected Analysis has no record, when the
receipt names a record for an Analysis outside the Selection's manifest, when
an Analysis appears twice, when a kept record's bytes no longer match the
checksum the receipt bound, when a record declares a `record_schema_version`
this registry does not accept, or when a record's source checksum/size/file,
method tier and reader capability no longer match the manifest that was
resolved, or when a record's `resolution_config.p_value_test` is not the
row's. A record without one was resolved before opengwasdb 0.14.0, by an engine
that did not act on the declaration, so it is never frozen. Records in a shared
checkpoint for Analyses outside the Selection
belong to other Selections and are not a failure. The fingerprint digest is
recomputed over the record's own inputs, and the source file's recorded
size/mtime are re-checked against disk, so an edited, replaced or stale record
is caught. This is the "wrong answer that looks like a right answer" guard
applied to membership.

**Resolution receipt.** A record's self-digest only proves it is internally
consistent. A record produced under different gates, ancestry reference or
fine-group map, extraction panel, reference-AF resources or resolver revision
still recomputes a valid self-digest, so a standalone `verify`/`emit` that only
recomputed it could freeze a stale Analysis. After a successful resolver
invocation the `resolve` stage therefore atomically writes
`<work-root>/<id>/resolver/resolution_receipt.json` (`receipt_schema_version`
2), with exactly these keys:

- `manifest_sha256` and `analysis_ids`: the resolver manifest's checksum and
  the Selection's Analyses in manifest order;
- `resolver`: the actual `opengwasdb resolve-analyses` argv, the settings
  digest, the opengwasdb version and git hash its index reported, and
  `override`: null, or the `path` and `sha256` of a `--resolver` executable
  that ran instead of the pinned one;
- `contract`: the registry-recomputable slice of the resolution contract
  (declared gates, MAF floor, reader capability, extraction panel, ancestry
  reference/group-map and reference-AF resource content fingerprints, and the
  installed resolver's content identity);
- `resolution_area`: the Source Collection's Resolution Area, an absolute path;
- `records`: for every `analysis_id`, the kept Resolution Record it was decided
  from, as `fingerprint_digest`, `record_sha256` and `record` (its path in the
  area);
- `receipt_schema_version` and `record_schema_version`.

A receipt with a missing or unknown key, a missing or relative
`resolution_area`, or a malformed record entry is refused; the accepted key set
is the constant `RECEIPT_KEYS`, which a new key extends explicitly. The receipt
names exactly the Selection's records, whether this run resolved or reused
them. Standalone `verify`/`emit` recompute the contract from the current
config, references and installed tool and require it to equal the receipt, read
exactly the records it names, and require each record's checksum and digest to
match it; a `--stage emit` without a prior successful `resolve` fails rather
than trusting hand-assembled records. The registry never re-derives the
resolver's statistics; it binds and re-checks the inputs that determine them.
Core count and the resolution root are recorded as evidence but are not part
of the contract, so neither changes it.

Receipts written before #284 (`receipt_schema_version` 1) bound records in the
Store Release's own Work Root, `<work-root>/<id>/resolver/records/`. They remain
the provenance of the candidates they produced: each emitted `release.yaml`
records its receipt's path and checksum in `source_snapshot.resolver_receipt`,
and nothing in Store Release Build reads them. This registry refuses to verify
one again, by name, rather than misreading it; a regeneration re-runs `resolve`.
To spare that run the work, an operator may first copy the old Work Root's
`resolver/records/<analysis_id>.json` files (not its `index.json`) into the
checkpoint the run will use, `checkpoint/<settings-digest>/`, while no run holds
the lock. `python3 -m manifest_generation.resolution_area_import --config
<release config> --source <old records directory>` does that for one or more
such directories (#290): it routes the records to the checkpoint the config's
resolver settings select, writes each atomically, keeps each through the area's
write-once path, and refuses, by name, a record that is not one the run could
have written (#290 review). The run's own evidence must be present and must
corroborate the record: a run with no `index.json`, a run with no receipt in the
Work Root's sibling `receipt/`, or an index naming no Analysis is refused, never
treated as nothing to check. A record must be named by that index, its
measurements (`assigned_ancestry`, `gate_reason`, `status`, `original_sd` and
`original_sd_method`, and its file name) must be the ones the index recorded,
and, when the receipt binds per-record sha256 (`record_digests`), its bytes must
match too. It must also be an Analysis of the Source Collection's checksummed
intent, its fingerprint must digest to the value it stores, and the
`source_file`/`source_recorded_sha256`/`source_recorded_bytes` it bound must be
the ones the collection's Acquisition Manifest records. Only a successful record
is seeded; a failed one would claim a measurement it does not have. The digest is
`release_checkpoint_digest(config)` in `manifest_generation.candidate_workflow`. The resolver resumes each record whose
fingerprint still matches, and re-resolves the rest, exactly as it would its own.

**Release policy and controlled exclusions (issue #152).** The registry, not the
resolver, decides membership. A ready Analysis whose Assigned Ancestry is not
the super-population the Selection expects (`release_policy.selection_superpopulation`,
`EUR` for OGS-00011), is unassigned, or was gated out on an EAF
orientation failure is excluded; a quantitative Analysis on the computable
`estimated_from_source_maf` tier whose phenotype SD is unavailable is excluded,
while one whose tier declares its scale (`declared_standardised`, Sun 2018) has
no SD to estimate -- the resolver reports `scale_already_declared`, the
`phenotype_sd` check is `not_applicable`, and it is included with `original_sd`
blank (#300);
a resolver `controlled_failure` is excluded. Each excluded row stays in
`analyses.tsv` with `exclude_from_build: true` and a machine-checkable reason in
`inclusion_reason`, and is explained in `sidecars/exclusions.tsv`. The
exclusions that test a measurement (zero build-eligible rows, the reviewed
placeholder-effect listing, EAF orientation, Assigned Ancestry against the
Selection, phenotype SD) are declared Quality Checks (#285, ADR 0036), and every
Analysis's result for each check is recorded in `sidecars/quality_checks.tsv`,
an optional Release Bundle contract file, passing or not. An Analysis an
exclusion check could not test is refused rather than included. Case-control
rows are included on `log_or`/`binary_trait` with their case/control counts and
an explicit SD skip; duplicate-content accessions are reported and never
collapsed. Because the candidate is a Candidate Bundle, no exclusion blocks the
bundle's existence — it is review material.

**Candidate output.**

```text
stores/OGS-00011/
  release.yaml              # status: candidate; frozen-snapshot evidence and executed command log
  build.yaml                # observed-only Hybrid Build Recipe (opengwasdb subcommand + flags)
  analyses.tsv              # membership: included rows plus exclude_from_build audit rows
  validation.yaml           # Phase B checks; observed Store measurements are null
  sidecars/
    source_readiness.tsv    # every frozen inventory row, with membership + duplicate group
    ancestry.tsv            # one row per selected Analysis
    sd_estimation.tsv       # one row per selected Analysis
    exclusions.tsv          # one row per excluded selected Analysis, with its reason
    reference_overlap.tsv   # one row per selected Analysis
    quality_checks.tsv      # one row per selected Analysis: every Quality Check's result
    analysis_targets.tsv    # only when Analyses have molecular targets: one row per targeted Analysis (#300)
    sparse_regions.tsv      # only for a region-filtered release: its filtering's plan, from acquisition (#300)
    filter_summary.tsv      # only for a region-filtered release: one row per filtered file, from acquisition (#300)
    not_imputed.json        # only when release_policy.not_imputed is declared: the Analyses a Hybrid completion leaves Observed-Only, bound in build.yaml (#618)
```

**Determinism and atomicity.** Aggregation is ordered by the frozen inventory,
not by completion order or worker count, and every numeric sidecar value is
formatted through the issue-#143 sub-tolerance formatter, so 1 worker and 64
workers produce byte-identical tables and sidecars. The pinned OpenGWASDB
Analysis schema is run over the included rows, and the bundle is then emitted
through the shared emitter, `src/manifest_generation/emit.py` (#248). The
emitter stages it under `stores/.staging/<id>/` (hidden, so
`bundle-check`/`index` cannot see a half-written candidate), runs
`bundle.check()` against the real registry and Manifest Generation's own rules
(#250), writes `summary.yaml`, and only
then swaps it into `stores/<id>/` in one step (`renameat2(RENAME_EXCHANGE)`,
falling back to a move with restore). It replaces only an earlier candidate: a
bundle with any later Release Status is refused, and needs a new Store Release
id. (OGS-00011's re-emit for #478 was the one owner-approved exception, and
the regeneration of its staged 0.4.0 bundle that the owner's #557 plan orders
followed the same route: each time its bundle was set back to `candidate` by
hand first; see ADR 0004. For its corrected release (#619) the owner ruled that
the validated bundle be amended by hand rather than emitted, since no emit is
possible without a full re-resolve; ADR 0004 records that too.) A killed resolver, a failed check or a refused emit leaves the previous
candidate untouched.

The command log in `release.yaml` records the operator invocation and the exact
`opengwasdb resolve-analyses` argv that ran. When a separate `--stage resolve`
run wrote the receipt, the log is that invocation, then the emitting one: the
stage ran the resolver, so its argv is evidence in the receipt
(`resolver.argv`; `release.yaml` records the receipt's sha256), not a command
(#557).
The candidate remains `status: candidate` until a human accepts it (see the
family README's human-review section).

